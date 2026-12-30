import fnmatch
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import takewhile
from pathlib import Path
from typing import cast

from bridge.agent_prefix import ROBOT, is_artifact_publish
from bridge.agent_typing import record_agent_typing
from bridge.board import (
    HINT_SENT,
    INJECT_BUDGET_BYTES,
    SYSTEM_CONVERSATION,
    Party,
    Recipient,
    is_delivery_owner,
    mark_user_parts_shown,
    merge_user_messages,
    next_hint_epoch,
    record_mail_turn,
    record_owner_message,
    retarget_open_messages,
    send_message,
    split_user_parts,
    take_delivery,
    take_user_messages,
    write_hint,
)
from bridge.claims import take_expired_claim_reminder
from bridge.claude import read_session_file
from bridge.codex import CODEX_INTERRUPT, is_codex_subagent_rollout, is_nested_codex_hook, map_transcript_to_agent
from bridge.codex_reads import find_codex_read_refusal
from bridge.command_rules import (
    CONFIRM_ENV,
    MIN_REASON_WORDS,
    RULE_REFUSED,
    TOOL_CONFIRM_MS,
    CommandRule,
    append_confirm,
    load_command_rules,
    read_confirms,
    take_tool_confirm,
)
from bridge.compaction import (
    COMPACT_AT_WINDOW_SHARE,
    PHASE_COMPACTING,
    PHASE_CONTINUE,
    PHASE_REQUESTED,
    WORKER_WINDOW_SHARE,
    estimate_pending_tokens,
    give_up_driving,
    is_context_full,
    is_near_threshold,
    is_request_delivered,
    load_keep,
    map_env_to_can_drive,
    read_phase,
    read_transcript_tail,
    record_context,
    record_failed_turns,
    reopen_before_clear,
    reset_after_compaction,
    take_phase,
)
from bridge.config import Config, db_path, load_config, state_dir
from bridge.db import (
    HOOK_BUSY_TIMEOUT_MS,
    HOOK_RETRY_BUSY_TIMEOUT_MS,
    connect,
    map_ms_to_local_time,
    now_ms,
    transaction,
)
from bridge.entry import import_modules
from bridge.errlog import log_error, log_slow
from bridge.feed import (
    find_command_waiver,
    find_cut_user_parts,
    find_waiver_asker,
    is_typed_user_message,
    release_dead_typing_claims,
    resolve_tab,
    spawn_typed_delivery,
    take_command_waiver,
)
from bridge.gbridge import find_safety_stop_at, hide_sandbox_logins
from bridge.gh_quota import find_quota_refusal, is_quota_spending
from bridge.gitinfo import GitInfo, read_git_info, read_repo_facts
from bridge.guard import (
    CLOSE,
    MERGE,
    MERGE_CHECK_BUDGET_S,
    PUSH,
    REPO_ENV_RE,
    SHELL_KEYWORDS,
    SSH_VALUE_OPTIONS,
    STACK_MERGE,
    WRAPPED,
    HostRepoReader,
    RepoReader,
    Unreadable,
    add_merge_base_targets,
    find_conflicts,
    find_held_writes,
    find_merge_blocks,
    find_substitution_end,
    list_commands_with_directory,
    list_input_files,
    list_wrapped_runs,
    map_command_to_targets,
    map_held_writes_to_lines,
    map_merge_blocks_to_lines,
    map_stack_targets_to_pr_targets,
    parse_gh_api_args,
    read_short_cluster,
    script_runs_push,
    segment_command,
    strip_prefixes,
)
from bridge.inject import (
    Packed,
    Part,
    add_part,
    add_parts,
    cap_context,
    pack_parts,
    save_later_parts,
    take_later_parts,
)
from bridge.leads import (
    add_tool_calls_since_worker,
    find_lead_of,
    find_lead_on_surface,
    find_outside_guild_refusal,
    forget_assistant_role,
    forget_lead_role,
    is_assistant_surface,
    is_conversation_locked,
    is_surface_locked,
    list_tab_lineage,
    take_assistant_role,
    take_lead_role,
)
from bridge.procinfo import process_age_us, process_args, process_start_ms
from bridge.refs import extract_refs
from bridge.registry import (
    Observation,
    ObserveResult,
    Surface,
    add_branch_refs,
    add_refs,
    is_nested_agent,
    is_seen_prompt,
    make_instance_id,
    map_env_to_surface,
    mark_ended,
    mark_prompt_seen,
    observe_instance,
    record_activity,
    record_prompt,
    record_reply,
    set_attention,
    set_start_source,
    take_english_name_nudge,
)
from bridge.secret_files import find_secret_read_refusal, prints_no_value, reads_only_example_files
from bridge.start_context import (
    KEEP_COMMAND,
    UNREADABLE_START_LINE,
    PendingStart,
    TakenStart,
    clear_pending_start,
    convert_assistant_to_parts,
    convert_keep_to_part,
    convert_lead_to_parts,
    finish_taken_start,
    has_pending_start,
    is_nested_tab,
    map_packed_to_keep_status,
    put_back_taken_start,
    read_constitution_part,
    read_start_parts,
    take_pending_start,
    write_pending_start,
)
from bridge.turncut import take_safety_stop, take_turn_cut

# Loaded late to keep other hooks fast, but with load_main's wait: a guard check must not pass because a reinstall
# hid a module for a moment.
GUARD_LATE_MODULES = (
    "bridge.title_guard",
    "bridge.restricted",
    "bridge.review_deps",
    "bridge.review_github",
    "bridge.backport",
)

HOOK_EVENTS = (
    "SessionStart", "UserPromptSubmit", "Stop", "SessionEnd", "PostToolUse", "PostToolUseFailure", "Notification",
    "PreToolUse", "StopFailure",
)  # fmt: skip
"""StopFailure: Claude Code runs it instead of Stop when an API error ends the turn, as the Mac's sleep does."""
ARTIFACT_HOOK = "ArtifactPublish"
FILE_HISTORY_HOOK = "FileHistory"
"""A PostToolUse hook of its own for the Artifact tool, outside the hint gate, so every publish reaches /pinned."""
_DELIVERY_EVENTS = frozenset({"SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure"})
_TOOL_CALL_EVENTS = frozenset({"PostToolUse", "PostToolUseFailure"})
_CONTEXT_EVENTS = frozenset({"UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop"})
_PIN_SOURCES = frozenset({"startup", "resume", "clear", "fork"})
_NON_TERMINAL_END_REASONS = frozenset({"clear", "resume", "compact"})
_HOOK_RUNS_KEPT = 5000
_MAIL_MIN_ROOM = 300
TASK_NOTIFICATION = "<task-notification>"
_RESULT_LINK_RE = re.compile(r"https?://\S|(?<![\w/])/p/[a-z0-9]")
_RESULT_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b|\b[a-z][\w.-]*#\d+\b")
"""A Linear-style issue key (XYZ-12) or a repo's PR (web#7): a result's mark when assistant_result_block is on."""
_HARNESS_PROMPT_PREFIXES = (
    TASK_NOTIFICATION, "<system-reminder>", "<local-command", "<command-name>", "[bridge]",
)  # fmt: skip


@dataclass(frozen=True)
class HookResult:
    instance_id: str | None
    output: str
    outcome: str
    pin_conversation: str | None = None
    hint_due: int | None = None


@dataclass(frozen=True)
class HookCaller:
    """A Claude that is no process here, a host worker: it stands as its tab's local process, which lives as long."""

    pid: int
    proc_start_ms: int
    surface: Surface
    kind: str
    git: GitInfo | None


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    if event == "rewake":
        try:
            from bridge.rewake import run_rewake  # it loads the HTTP client, which hooks never use
        except ImportError:
            log_error("hook rewake", traceback.format_exc())
            return 0
        return run_rewake()
    if event == ARTIFACT_HOOK:
        return run_artifact_hook()
    if event == FILE_HISTORY_HOOK:
        return run_file_history_hook()
    if event not in HOOK_EVENTS and event != CODEX_INTERRUPT:
        log_error("hook", f"unknown hook event {event!r}")
        return 0
    return run_hook(event)


def run_hook(event: str) -> int:
    """Entry point for every hook: fail open, never block the session, always exit 0."""
    event_ns = time.time_ns()
    output = ""
    payload: dict[str, object] = {}
    config: Config | None = None
    try:
        payload = map_stdin_to_payload(sys.stdin.read())
        config = load_config()
        if event == "PreToolUse":
            import_modules(GUARD_LATE_MODULES)
        conn = connect(db_path(), HOOK_BUSY_TIMEOUT_MS)
        try:
            if event == "PreToolUse":
                result = HookResult(None, handle_pre_tool_use(conn, payload, config, env=os.environ), "ok")
            elif event == "SessionStart":
                try:
                    result = handle_hook(conn, event, payload, os.environ, config, event_ns, measure=True)
                except Exception:
                    _log_hook_error(event, payload)
                    result = handle_failed_start(conn, payload, os.environ, config, event_ns)
            else:
                result = handle_hook(conn, event, payload, os.environ, config, event_ns, measure=True)
            if event == "PostToolUse":
                record_typing_that_ran(conn, payload, os.environ)
        finally:
            conn.close()
        output = result.output
        if result.pin_conversation and result.instance_id:
            spawn_pin_restore(result.instance_id, result.pin_conversation)
    except Exception:
        _log_hook_error(event, payload)
        try:
            if event == "PreToolUse" and config:
                output = find_text_denial(None, payload, config, env=os.environ)
        except Exception:
            _log_hook_error(event, payload)
    if event == "PostToolUse":
        output = hide_sandbox_logins(payload, output, log_error)
    if output:
        sys.stdout.write(output)
    return 0


def _log_hook_error(event: str, payload: dict[str, object]) -> None:
    # Not in the context: repeats of one error are counted per context, over all tabs.
    log_error(f"hook {event}", f"conversation {payload.get('session_id')}\n{traceback.format_exc()}")


def run_artifact_hook() -> int:
    """Fails open like every hook: a publish that cannot be pinned leaves a line in errors.log, never blocks."""
    try:
        from bridge.pins import PinError  # only this hook needs it
    except ImportError:
        log_error(f"hook {ARTIFACT_HOOK}", traceback.format_exc())
        return 0
    try:
        payload = map_stdin_to_payload(sys.stdin.read())
        config = load_config()
        conn = connect(db_path(), HOOK_BUSY_TIMEOUT_MS)
        try:
            from bridge.artifacts import capture_artifact_publish  # only this hook needs it

            with transaction(conn, retry_busy_timeout_ms=HOOK_RETRY_BUSY_TIMEOUT_MS):
                capture_artifact_publish(conn, config, payload, os.environ, time.time_ns() // 1_000_000)
        finally:
            conn.close()
    except PinError as error:
        log_error(f"hook {ARTIFACT_HOOK}", str(error))
    except Exception:
        log_error(f"hook {ARTIFACT_HOOK}", traceback.format_exc())
    return 0


def _mark_file_settled() -> None:
    """The shell gate names a marker file in BRIDGE_FILE_HISTORY_MARKER; while it exists the gate starts no Python."""
    marker = os.environ.get("BRIDGE_FILE_HISTORY_MARKER")
    if marker:
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        Path(marker).touch()


def run_file_history_hook() -> int:
    """Fails open and never denies: any error leaves a line in errors.log and the tool runs as it would."""
    try:
        payload = map_stdin_to_payload(sys.stdin.read())
        config = load_config()
        raw_input = payload.get("tool_input")
        file_path = cast(dict[str, object], raw_input).get("file_path") if isinstance(raw_input, dict) else None
        session = _str(payload, "session_id")
        if not config.file_history_on_first_touch or not session or not isinstance(file_path, str):
            _mark_file_settled()
            return 0
        from bridge.file_history import FILE_HISTORY_TOOLS, find_first_touch_history  # only this hook needs it

        if payload.get("tool_name") not in FILE_HISTORY_TOOLS:
            return 0
        conn = connect(db_path(), HOOK_BUSY_TIMEOUT_MS)
        try:
            history, settled = find_first_touch_history(conn, config, session, file_path)
        finally:
            conn.close()
        if settled:
            _mark_file_settled()
        if history:
            sys.stdout.write(convert_context_to_hook_output("PreToolUse", history))
    except Exception:
        log_error(f"hook {FILE_HISTORY_HOOK}", traceback.format_exc())
    return 0


_KILL_BY_NAME = frozenset({"pkill", "killall"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_SHELL_VALUE_OPTIONS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_SUDO_VALUE_OPTIONS = frozenset({"-u", "-g", "-U", "-C", "-D", "-h", "-p", "-r", "-t"})
_XARGS_VALUE_OPTIONS = frozenset({"-n", "-L", "-I", "-P", "-s", "-d", "-E", "-a"})


CARD_ANSWER_REFUSAL = "bridge: only the owner answers their cards, on the dashboard."
# Read from the raw text: a mistake-stopper for the plain routes, not a parser a deliberate dodge cannot get past.
_CARD_ANSWER_URL_RE = re.compile(r"/api/items/[^/\s]+/(?:answer|reply)\b")
_LIVE_STATE_RE = re.compile(
    r"\.local/state/bridge(?![\w.-])|\.guild-[a-z0-9-]+/state(?![\w.-])|(?:BRIDGE_STATE_DIR|GUILD_HOME)\b|\bdb_path\(\)"
    # A database given as a bare variable may be the live one.
    r"|\bsqlite3\s+(?:-\S+\s+)*[\"']?\$\{?\w+\}?[\"']?(?!\S)"
)
_CARD_WRITE_SQL_RE = re.compile(r"\b(?:update|into|delete\s+from)\s+user_items\b", re.I)


_HTTP_CLIENTS = frozenset({"curl", "wget", "http", "https", "httpie", "xh"})
_SCRIPT_HTTP_RE = re.compile(r"urllib|requests|fetch|httpx|http\.client|XMLHttpRequest")
_SCRIPT_PROGRAM_RE = re.compile(r"python[\d.]*|node(?:js)?")


def is_card_answer(command: str) -> bool:
    """An HTTP client (curl, wget, httpie, python or node with a request library in -c/-e) posting to a card's answer
    or reply route, or a hand write of the cards' table in bridge's own database, would arm a production waiver the
    owner never gave. Text that only names the route (a heredoc, an echo, a comment) is data."""
    return _runs_card_route_client(command) or (
        "sqlite3" in command and bool(_CARD_WRITE_SQL_RE.search(command)) and _names_live_db(command)
    )


def _names_live_db(command: str) -> bool:
    return bool(_LIVE_STATE_RE.search(command)) or str(state_dir()) in command


def _runs_card_route_client(command: str, depth: int = 0) -> bool:
    if not _CARD_ANSWER_URL_RE.search(command):
        return False
    for tokens, _ in segment_command(command):
        words = _drop_command_prefix(tokens)
        program = os.path.basename(words[0]) if words else ""
        if any(_CARD_ANSWER_URL_RE.search(w) for w in words):
            scripted = _SCRIPT_PROGRAM_RE.fullmatch(program) and any(_SCRIPT_HTTP_RE.search(w) for w in words)
            if program in _HTTP_CLIENTS or scripted:
                return True
        if depth < 2 and any(_runs_card_route_client(t, depth + 1) for t in _list_inner_commands(program, words)):
            return True
    return False


def find_kill_by_name_refusal(command: str, depth: int = 0) -> str | None:
    """A name or pattern also matches other sessions' processes, the owner's own and shared ones: kill by PID. Read
    with the guard's lexer, so quoted text, heredoc bodies and comments are data; a command run through ssh or a
    shell's -c is read too."""
    segments = segment_command(command)
    for index, (tokens, joined_by) in enumerate(segments):
        words = _drop_command_prefix(tokens)
        program = os.path.basename(words[0]) if words else ""
        after = segments[index + 1] if index + 1 < len(segments) else None
        before = segments[index - 1] if index else None
        if (
            program in _KILL_BY_NAME
            or (program == "kill" and any(w.startswith("`pgrep") for w in words))
            or (program == "kill" and words[-1] == "$" and after is not None and after[1] == "("
                and _program_of(after[0]) == "pgrep")
            or (program == "xargs" and joined_by in ("|", "|&") and before is not None
                and _program_of(before[0]) == "pgrep"
                and _xargs_program(words) == "kill")
        ):  # fmt: skip
            return (
                "killing by name or pattern (pkill, killall, pgrep | xargs kill, kill $(pgrep …)) can hit other "
                "sessions' and the owner's processes. Find the PID first (pgrep -fl …, ps), check it is yours, then "
                "kill <PID>."
            )
        if depth < 2:
            for text in _list_inner_commands(program, words):
                if refusal := find_kill_by_name_refusal(text, depth + 1):
                    return refusal
    return None


CODEX_STDIN_REFUSAL = "codex exec reads stdin and waits on it: add < /dev/null (or pipe the prompt in with -)."
_CODEX_VALUE_OPTIONS = frozenset({"-C", "--cd", "-c", "--config", "-m", "--model", "-p", "--profile"})
_CODEX_INFO_FLAGS = frozenset({"-h", "--help", "-V", "--version"})
_STDIN_REDIRECT_RE = re.compile(r"\d*<")


def find_codex_stdin_refusal(command: str) -> str | None:
    """Top-level segments only: a run wrapped in bash -c, ssh, ( ) or { } is not read."""
    redirections: list[list[str]] = []
    segments = segment_command(command, redirections=redirections)
    # Unbalanced quotes give no segments, though redirections read before them stay listed.
    if not segments:
        return None
    depth = 0
    for (tokens, joined_by), redirected in zip(segments, redirections, strict=True):
        depth += (joined_by == "(") - (joined_by == ")") + (tokens[:1] == ["{"]) - (tokens[:1] == ["}"])
        words = _drop_command_prefix(tokens)
        if depth > 0 or not words or os.path.basename(words[0]) != "codex" or _CODEX_INFO_FLAGS & set(words):
            continue
        at = 1
        while at < len(words) and words[at].startswith("-"):
            at += 1 + (words[at] in _CODEX_VALUE_OPTIONS)
        if (
            words[at : at + 1] in (["exec"], ["e"])
            and joined_by not in ("|", "|&")
            and not any(_STDIN_REDIRECT_RE.match(r) for r in redirected)
            and not any(w.startswith("<<") for w in words)
        ):  # fmt: skip
            return CODEX_STDIN_REFUSAL
    return None


# agtermctl acts on the tab the owner is looking at when no --target is given.
_AGTERM_TAB_WRITES = frozenset({"rename", "close", "context", "info", "tint", "type", "restart", "restore", "move"})
UNTARGETED_AGTERM_REFUSAL = (
    "agtermctl session {verb} without --target acts on the tab the owner has selected, not on yours. Add "
    '--target "$AGTERM_SESSION_ID" for your own tab, or the tab\'s id.'
)


def find_untargeted_agterm_refusal(command: str, depth: int = 0) -> str | None:
    for tokens, _ in segment_command(command):
        words = strip_prefixes(_drop_command_prefix(tokens))
        program = os.path.basename(words[0]) if words else ""
        if (
            program == "agtermctl"
            and words[1:2] == ["session"]
            and words[2:3] and words[2] in _AGTERM_TAB_WRITES
            and not any(w == "--target" or w.startswith("--target=") or w in ("-h", "--help") for w in words[3:])
        ):  # fmt: skip
            return UNTARGETED_AGTERM_REFUSAL.format(verb=words[2])
        if depth < 2:
            for text in _list_inner_commands(program, words):
                if refusal := find_untargeted_agterm_refusal(text, depth + 1):
                    return refusal
    return None


def _list_inner_commands(program: str, words: list[str]) -> list[str]:
    """The command lines an ssh or a shell's -c runs."""
    if program == "ssh":
        remote = _map_ssh_to_remote_command(words)
        return [remote] if remote else []
    if program in _SHELLS:
        return [
            words[at + 1]
            for at, w in enumerate(words[:-1])
            if (w[:1] == "-" and w[1:2] != "-" and "c" in w and w[1:].isalpha() and len(w) < 8)
        ]
    return []


def _map_ssh_to_remote_command(words: list[str]) -> str:
    """ssh reads options before and after the destination (-ti key, -ikey, box -t) and joins the remaining words with
    spaces, as the remote shell then reads them."""
    at, seen_host = 1, False
    while at < len(words):
        word = words[at]
        if word == "--":
            at += 1
            if seen_host:
                break
        elif word.startswith("-") and len(word) > 1:
            at += 1
            for end, letter in enumerate(word[1:], 2):
                if "-" + letter in SSH_VALUE_OPTIONS:
                    at += 1 if end == len(word) else 0
                    break
        elif not seen_host:
            seen_host = True
            at += 1
        else:
            break
    return " ".join(words[at:])


def _reads_script_on_stdin(program: str, words: list[str]) -> bool:
    """A shell with no -c and no script file, or ssh with no remote command or one such shell, runs a heredoc as
    commands."""
    words = _drop_redirections(words)
    if program == "ssh":
        remote = _map_ssh_to_remote_command(words)
        first = segment_command(remote)[:1] if remote else []
        inner = _drop_command_prefix(first[0][0]) if first else []
        shell = os.path.basename(inner[0]) if inner else ""
        return not remote or (shell in _SHELLS and _reads_script_on_stdin(shell, inner))
    if program not in _SHELLS or _list_inner_commands(program, words):
        return False
    at = 1
    while at < len(words) and words[at][:1] in "-+":
        letters = words[at][1:] if words[at][:1] == "-" and words[at][1:].isalpha() else ""
        if "n" in letters:
            return False
        if "s" in letters:
            return True
        at += 2 if words[at] in _SHELL_VALUE_OPTIONS else 1
    return at >= len(words)


def _drop_redirections(words: list[str]) -> list[str]:
    """<<EOF, << EOF, 2>&1, > out: redirections, not the program's arguments."""
    kept: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
        elif _REDIRECT_RE.match(word):
            skip = bool(_BARE_REDIRECT_RE.fullmatch(word))
        else:
            kept.append(word)
    return kept


_UNNAMED_CLUSTER = (
    "bridge: this command names no cluster, so it runs against this machine's default context, which differs per "
    "machine and may be production. Add --context <cluster> (helm: --kube-context <cluster>); "
    "kubectl config get-contexts lists them."
)
_DEFAULT_SWITCH = (
    "bridge: kubectl config use-context, set-context --current, kubectx and kubens change the default cluster or "
    "namespace for every session on this machine. Leave the default alone and name the cluster on each command: "
    "--context <cluster> (helm: --kube-context <cluster>)."
)
# Global options of kubectl, helm and k9s that take their value as the next word, so it is not read as a subcommand.
_CLUSTER_VALUE_OPTIONS = frozenset({
    "-n", "--namespace", "--context", "--kube-context", "--cluster", "--user", "--kubeconfig", "-s", "--server",
    "--token", "--as", "--as-group", "--as-uid", "--request-timeout", "-v", "--v", "--cache-dir",
    "--certificate-authority", "--client-certificate", "--client-key", "--tls-server-name", "--username",
    "--password", "--profile", "--profile-output", "--log-file", "--log-dir", "--kube-apiserver", "--kube-token",
    "--kube-as-user", "--kube-as-group", "--kube-ca-file", "--kube-tls-server-name", "--registry-config",
    "--repository-config", "--repository-cache", "--burst-limit", "--qps", "-c", "--command", "-l", "--logLevel",
    "--logFile", "-r", "--refresh", "-o", "--output", "--template", "--sort-by", "--field-selector", "--selector",
    "-L", "--label-columns", "--chunk-size", "--timeout", "--set", "--set-string", "--set-file", "--set-json",
    "--set-literal", "--values", "--raw",
})  # fmt: skip
_CLUSTER_VALUE_LETTERS = frozenset("nsvclroL")
# Root booleans of kubectl, helm and k9s: before the verb, any other flag written without = takes the next word, as
# cobra reads it (kubectl -f web.yaml apply).
_CLUSTER_ROOT_BOOLEANS = frozenset({
    "-h", "--help", "--insecure-skip-tls-verify", "--match-server-version", "--warnings-as-errors",
    "--disable-compression", "--debug", "-A", "--all-namespaces", "--headless", "--logoless", "--crumbsless",
    "--splashless", "--readonly", "--write",
})  # fmt: skip
# kubectl explain is not here: it reads the resource schema from the cluster's API server.
_KUBECTL_LOCAL = frozenset({"config", "completion", "kustomize", "help", "options", "plugin"})
_HELM_LOCAL = frozenset({
    "template", "lint", "package", "repo", "dependency", "dep", "show", "inspect", "pull", "fetch", "push",
    "registry", "create", "version", "completion", "env", "plugin", "search", "verify", "help",
})  # fmt: skip
_K9S_LOCAL = frozenset({"version", "help", "info", "completion"})


def find_unnamed_cluster_refusal(command: str) -> str | None:
    """A kubectl, helm or k9s command that names no context runs against the machine's default one, which differs per
    machine and changes; a command that changes that default changes it for every session."""
    for line, _ in _list_command_lines(command):
        for words, _ in line:
            program = os.path.basename(words[0]) if words else ""
            if refusal := _map_cluster_command_to_refusal(program, words[1:]):
                return refusal
    return None


def _list_command_lines(
    command: str, depth: int = 0, chained_outside: bool = False
) -> Generator[tuple[list[tuple[list[str], str]], bool]]:
    """The command line, then each one it runs through ssh, a shell's -c, a heredoc fed to a shell and a command
    substitution in double quotes or backticks: segments of words with the operator before each, and whether the line
    or one around it joins more than one step by ;, &&, ||, & or a newline. Read like the kill guard: quoted text,
    heredoc bodies and comments are data; redirections (2>/dev/null, > out) are not words of the command."""
    bodies: list[tuple[int, str]] = []
    expanding: list[tuple[int, str]] = []
    substitutions: list[str] = []
    segments = [
        (_drop_command_prefix(tokens), joined_by)
        for tokens, joined_by in segment_command(
            command, heredoc_bodies=bodies, substitutions=substitutions, redirections=[], expanding_bodies=expanding
        )
    ]
    steps = sum(1 for words, joined_by in segments if words and joined_by not in ("|", "|&"))
    chained = chained_outside or steps > 1
    yield segments, chained
    if depth >= 2:
        return
    bodies_by_owner: dict[int, list[str]] = {}
    for owner, body in bodies:
        bodies_by_owner.setdefault(owner, []).append(body)
    inner: list[str] = [*substitutions, *(s for _, body in expanding for s in _list_substitutions(body))]
    for index, (words, _) in enumerate(segments):
        program = os.path.basename(words[0]) if words else ""
        inner += _list_inner_commands(program, words)
        if words and program not in _SHELLS:
            inner += [shlex.join(run) for run in list_wrapped_runs(words) if run]
        if index in bodies_by_owner and _reads_script_on_stdin(program, words):
            inner += bodies_by_owner[index]
    for text in inner:
        yield from _list_command_lines(text, depth + 1, chained)


def _list_substitutions(body: str) -> list[str]:
    """The $( ) and backtick commands the shell runs while expanding an unquoted heredoc's body."""
    found: list[str] = []
    at = 0
    while (start := body.find("$(", at)) >= 0:
        if start and body[start - 1] == "\\":
            at = start + 2
            continue
        end = find_substitution_end(body, start + 2)
        if end < 0:
            break
        found.append(body[start + 2 : end])
        at = end + 1
    return [*found, *body.split("`")[1:-1:2]]


def _map_cluster_command_to_refusal(program: str, all_args: list[str]) -> str | None:
    if program in ("kubectx", "kubens"):
        return _DEFAULT_SWITCH
    if program not in ("kubectl", "helm", "k9s"):
        return None
    # After --, words belong to the command kubectl exec or helm's post-renderer runs.
    args = all_args[: all_args.index("--")] if "--" in all_args else all_args
    positional = _list_positionals(args)
    if program == "kubectl" and (
        positional[:2] in (["config", "use-context"], ["config", "use"])
        or (positional[:2] == ["config", "set-context"] and _is_on(args, "--current"))
        or (positional[:3] in (["config", "set", "current-context"], ["config", "unset", "current-context"]))
    ):
        return _DEFAULT_SWITCH
    if _option_value(args, "--kube-context" if program == "helm" else "--context"):
        return None
    if "-h" in args or "--help" in args:
        return None
    if not positional:
        # Bare kubectl and helm print their help; bare k9s opens the default cluster.
        return _UNNAMED_CLUSTER if program == "k9s" else None
    first = positional[0]
    if program == "kubectl" and (
        first in _KUBECTL_LOCAL or (first == "version" and _is_on(args, "--client")) or _is_on(args, "--local")
    ):
        return None
    validated = first == "template" and (_is_on(args, "--validate") or "--dry-run=server" in args)
    if program == "helm" and ((first in _HELM_LOCAL and not validated) or "--dry-run=client" in args):
        return None
    if program == "k9s" and first in _K9S_LOCAL:
        return None
    return _UNNAMED_CLUSTER


_KEPT_SANDBOX = (
    "bridge: PR {number} asks to keep its sandbox (PERSIST_SANDBOX in its body): remove the flag from the PR body "
    "first, or the next CI run recreates the sandbox"
)
_UNREAD_SANDBOX_PR = (
    "bridge: could not read PR {number} on GitHub ({error}), so nobody knows whether it asks to keep its sandbox "
    "(PERSIST_SANDBOX in its body). Nothing was deleted; {next_step}"
)
SANDBOX_READS_S = 3.0
"""All reads of one command together: past the hook's own timeout (5 s) the delete would run unchecked."""
_SANDBOX_NAMES_RE = {"kubectl": re.compile(r"pr-(\d+)"), "helm": re.compile(r"[a-z][a-z0-9]*-pr-(\d+)")}


def find_kept_sandbox_refusal(config: Config, command: str) -> str | None:
    """helm uninstall <release>-pr-<N> or kubectl delete ns pr-<N> while open PR <N> of a sandbox repo carries
    PERSIST_SANDBOX: CI recreates the sandbox on its next run. A closed PR runs no CI, so its sandbox may go. The
    body is read from GitHub now: the stored one is as old as the last poll. Only the plain routes: a mistake-stopper,
    not a lock."""
    numbers = _list_deleted_sandboxes(command) if config.sandbox_repos else []
    if not numbers:
        return None
    from bridge.review_github import GitHubError, RoundOver, bound_gh_round, fetch_sandbox_kept

    with bound_gh_round(SANDBOX_READS_S):
        for number in numbers:
            try:
                kept = [fetch_sandbox_kept(repo, number, SANDBOX_READS_S) for repo in config.sandbox_repos]
            except (GitHubError, RoundOver) as exc:
                error = "no answer in time" if isinstance(exc, RoundOver) else str(exc)
                step = "run it again once GitHub answers, for one PR at a time"
                return _UNREAD_SANDBOX_PR.format(number=number, error=error, next_step=step)
            if True in kept:
                return _KEPT_SANDBOX.format(number=number)
            if False not in kept:
                # GitHub also answers 404 for a repo this login cannot see.
                step = "check the number, and that gh is signed in with access to the repo"
                return _UNREAD_SANDBOX_PR.format(number=number, error="no such PR, or no access", next_step=step)
    return None


def _list_deleted_sandboxes(command: str) -> list[int]:
    numbers: list[int] = []
    for line, _ in _list_command_lines(command):
        for words, _ in line:
            program = os.path.basename(words[0]) if words else ""
            if program not in _SANDBOX_NAMES_RE:
                continue
            args = [word for word in words[1:] if word != "--"]
            verbs = ("uninstall", "un", "delete", "del") if program == "helm" else ("delete",)
            positional = _list_positionals(args, limit=None, value_options=_KUBECTL_DEPLOY_VALUE_OPTIONS)
            if not positional or positional[0] not in verbs:
                continue
            names = positional[1:]
            if program == "kubectl":
                kinds = ("ns", "namespace", "namespaces")
                typed = [t.split("/", 1) for t in names if "/" in t]
                names = [n for k, n in typed if k in kinds] + (names[1:] if names[:1] and names[0] in kinds else [])
            numbers += [int(found[1]) for name in names if (found := _SANDBOX_NAMES_RE[program].fullmatch(name))]
    return list(dict.fromkeys(numbers))


_SECRET_VALUES = (
    "bridge: this prints secret values (kubectl get secret with -o json, yaml, jsonpath, go-template or "
    "custom-columns). Never read secret values, even filtered. Key names only: kubectl describe secret <name>."
)
_CLAUDE_LOGIN = (
    "bridge: never log out of Claude or touch its keychain entry: one login serves every session on this Mac. "
    "This command would {what}."
)
_PERMISSION_PROBE = (
    "bridge: read-only AWS excludes permission probes (aws iam simulate-*): they raise security alerts. Stop at the "
    "first AccessDenied and report it."
)
_CHAINED_APPLY = (
    "bridge: {what} runs alone, not chained with other steps by ;, &&, || or a newline: a step that fails or does "
    "something else must not run with it unseen. Run it as its own command and read its result first."
)
_PROD_VERB = (
    "bridge: {context} is a production context, and {program} {verb} there is refused for every session. Read it "
    "with get, describe, logs or top.{writable} {other_writes} Typing it into a tab is refused too."
)
_PROD_CARD = (
    "For anything else, send {assistant} the exact command for a card: once {owner} approves the card, the session "
    "that asked for it may run the same command once, within 15 minutes."
)
_APPROVED_FOR_ANOTHER = (
    "bridge: {owner_at_start} approved this command, but only for the session that asked for it: {asker}. Tell it to "
    "run the command itself, once, exactly as on the card, before {until}. This try did not use the approval up."
)
_PROD_OWNER_RUNS = "{owner_at_start} runs anything else there themselves: no card can approve it."
_PROD_WRITABLE = (
    " In a namespace named literally with -n that matches {namespaces}, with no word the shell fills in ($ or a "
    "backtick), a deploy passes: kubectl apply -f without --prune, delete pod, rollout, scale or set "
    "image/env/resources on deployments, statefulsets or daemonsets, and helm upgrade, install or rollback."
)
_TYPED_SHELL = (
    "bridge: an agent may not type a '!' shell command into a tab. Run it with the Bash tool; what this guard refuses "
    "there only the owner runs."
)
_UNREAD_CONTEXT = (
    "bridge: the context of this {program} {verb} is {context}, which the shell fills in, so the guard cannot tell "
    "whether it is production. Name the context literally."
)
_SAFE_OUTPUTS = frozenset({"", "name", "wide"})
# What a production context allows; every other verb is refused, and with no verb kubectl and helm print help.
_PROD_KUBECTL_READS = frozenset({
    "", "get", "describe", "logs", "top", "explain", "api-resources", "api-versions", "version", "cluster-info",
    "diff", "events", "wait", *_KUBECTL_LOCAL,
})  # fmt: skip
_PROD_KUBECTL_SUBCOMMAND_READS = (["auth", "can-i"], ["auth", "whoami"], ["rollout", "status"], ["rollout", "history"])
_PROD_HELM_READS = frozenset({
    "", "list", "ls", "status", "history", "hist", "get", "show", "template", "search", "version", "diff",
    *_HELM_LOCAL,
})  # fmt: skip
# What a deploy to a writable namespace on a production context runs; anything else there needs the owner's waiver.
_WORKLOAD_KINDS = frozenset({
    "deployment", "deployments", "deploy", "statefulset", "statefulsets", "sts", "daemonset", "daemonsets", "ds",
})  # fmt: skip
_POD_KINDS = frozenset({"pod", "pods", "po"})
_WORKLOAD_VERBS = (
    ["rollout", "restart"], ["rollout", "undo"], ["rollout", "status"], ["scale"], ["set", "image"], ["set", "env"],
    ["set", "resources"],
)  # fmt: skip
_HELM_DEPLOYS = frozenset({"upgrade", "install", "rollback"})
# Options of those verbs that take the next word as their value, so it is not read as a target.
_KUBECTL_DEPLOY_VALUE_OPTIONS = _CLUSTER_VALUE_OPTIONS | {
    "-f", "--filename", "-k", "--kustomize", "--replicas", "--current-replicas", "--resource-version", "--to-revision",
    "--containers", "--from", "--prefix", "-e", "--env", "--keys", "--limits", "--requests", "--image",
    "--grace-period", "--field-manager",
}  # fmt: skip
_NAMESPACE_NAME_RE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
# kubectl verbs whose words after -- are a command run in a container: read as a command line of their own.
_KUBECTL_CONTAINER_RUNS = frozenset({"exec", "debug", "run"})
_CLAUDE_VALUE_OPTIONS = frozenset({
    "--add-dir", "--agent", "--agents", "--allowedTools", "--allowed-tools", "--append-system-prompt",
    "--append-system-prompt-file", "--autocompact", "--betas", "--debug-file", "--disallowedTools",
    "--disallowed-tools", "--effort", "--environment", "--fallback-model", "--file", "--input-format", "--json-schema",
    "--max-budget-usd", "--max-turns", "--mcp-config", "--model", "-n", "--name", "--output-format",
    "--permission-mode", "--permission-prompts", "--plugin-dir", "--plugin-url", "--session-id", "--setting-sources",
    "--settings", "--system-prompt", "--system-prompt-file", "--system-prompt-snapshot", "--tools",
})  # fmt: skip
# Options whose value is optional: commander takes the next word as it unless that starts with -.
_CLAUDE_OPTIONAL_VALUE_OPTIONS = frozenset({
    "-d", "--debug", "-r", "--resume", "-w", "--worktree", "--cloud", "--from-pr", "--prompt-suggestions",
    "--remote-control", "--teleport",
})  # fmt: skip
_AWS_BOOLEANS = frozenset({
    "--debug", "--no-verify-ssl", "--no-paginate", "--no-sign-request", "--no-cli-pager", "--cli-auto-prompt",
    "--no-cli-auto-prompt",
    "--only-show-errors", "--quiet", "-q", "--recursive", "--dryrun", "--delete", "--no-progress",
})  # fmt: skip
_TMUX_SEND_VALUE_OPTIONS = frozenset({"-t", "-N", "-c"})
_AGTERM_VALUE_OPTIONS = frozenset({"--pane", "--target", "--socket", "--window", "--pane-id"})


def find_rule_refusal(command: str, config: Config, depth: int = 0, chained_outside: bool = False) -> str | None:
    """Prod and secrets rules, said in the refusal rather than in every session's context: no secret values read, no
    Claude logout, no AWS permission probe, no admin rights on GitHub, no fast gh run watch, a secret or cluster apply
    run alone, and on a production context only reads. Read through ssh, a shell's -c and the rest as the cluster
    check reads them, and a command kubectl exec runs in a container too. An alias defined in the command itself
    (k=kubectl) is not followed: that is evasion."""
    for line, chained in _list_command_lines(command, chained_outside=chained_outside):
        for words, _ in line:
            program = os.path.basename(words[0]) if words else ""
            if _asks_help(program, words[1:]):
                continue
            if refusal := _map_command_to_rule_refusal(program, words[1:], config, depth):
                return refusal
            if chained and (applied := _name_apply(program, words[1:])):
                return _CHAINED_APPLY.format(what=applied)
            inside = _map_container_run_to_command(program, words[1:]) if depth < 2 else None
            if inside and (refusal := find_rule_refusal(inside, config, depth + 1, chained)):
                return refusal
    return None


_RULE_CONFIRM = (
    "bridge rule {id} needs confirmation: {says} If you checked and it is right, run the same command again prefixed "
    f"with {CONFIRM_ENV}='{{id}}: <what you checked and what you found>'. Your reason is logged for review."
)
_TOOL_RULE_CONFIRM = (
    "bridge rule {id} needs confirmation: {says} If you checked and it is right, run "
    f"{CONFIRM_ENV}='{{id}}: <what you checked and what you found>' true with the Bash tool, then make this call again "
    f"within {TOOL_CONFIRM_MS // 60_000} minutes. Your reason is logged for review."
)
_GIT_VALUE_OPTIONS = frozenset({
    "-C", "-c", "--config-env", "--git-dir", "--work-tree", "--namespace", "-m", "--message", "-F", "--file",
    "--author", "--date", "-t", "--template", "--cleanup", "--fixup", "--squash", "--reuse-message",
    "--reedit-message", "--trailer", "--pathspec-from-file",
})  # fmt: skip
# Options whose next word is their value, so a word after one is never read as a subcommand or a flag.
_HELM_VALUE_OPTIONS = _CLUSTER_VALUE_OPTIONS | {
    "-f", "--values", "--version", "--description", "--set", "--set-string", "--set-file", "--set-json", "--timeout",
    "--repo", "--post-renderer", "-o", "--output",
}  # fmt: skip
_GREP_VALUE_OPTIONS = frozenset({
    "-e", "--regexp", "-f", "--file", "-m", "--max-count", "-A", "-B", "-C", "-g", "--glob", "-t", "--type",
})  # fmt: skip
_RULE_VALUE_OPTIONS = {
    "git": _GIT_VALUE_OPTIONS, "helm": _HELM_VALUE_OPTIONS, "agtermctl": _AGTERM_VALUE_OPTIONS,
    "grep": _GREP_VALUE_OPTIONS, "rg": _GREP_VALUE_OPTIONS,
}  # fmt: skip


def find_command_rule_refusal(payload: dict[str, object], config: Config) -> str | None:
    """The rule list of command_rules.toml, checked after the rules in code: a refusal, or a request for a confirm."""
    try:
        rules = load_command_rules()
    except (OSError, ValueError):
        log_error("hook PreToolUse", f"command rules not read: {traceback.format_exc(limit=1)}")
        return None
    session = _str(payload, "session_id") or ""
    tool = _str(payload, "tool_name") or ""
    raw_input = payload.get("tool_input")
    tool_input = cast(dict[str, object], raw_input) if isinstance(raw_input, dict) else {}
    command = tool_input.get("command")
    if tool == "Bash" and isinstance(command, str):
        return _find_command_refusal(command, rules, config, session)
    for rule in rules:
        value = tool_input.get(rule.field) if tool in rule.tools else None
        if not value or str(value).casefold() in (u.casefold() for u in rule.unless):
            continue
        if rule.action == "refuse":
            return RULE_REFUSED.format(id=rule.id, says=rule.says)
        if not take_tool_confirm(session, rule.id, tool):
            return _TOOL_RULE_CONFIRM.format(id=rule.id, says=rule.says)
    return None


def _find_command_refusal(command: str, rules: tuple[CommandRule, ...], config: Config, session: str) -> str | None:
    lines = _list_rule_lines(command)
    confirm = _read_confirm(command)
    fired = [
        r for r in rules
        if r.match and any(_find_matched_pattern(r, w, config, profile) for w, profile in lines)
    ]  # fmt: skip
    if not fired and confirm is not None:
        # A tool call carries no command to prefix: its confirm comes in a command of its own.
        fired = [r for r in rules if r.tools and r.action == "confirm" and r.id == confirm[0]]
    if not fired:
        return None
    if refused := next((r for r in fired if r.action == "refuse"), None):
        return RULE_REFUSED.format(id=refused.id, says=refused.says)
    rule = next((r for r in fired if confirm is None or r.id != confirm[0]), fired[0])
    request = (_TOOL_RULE_CONFIRM if rule.tools else _RULE_CONFIRM).format(id=rule.id, says=rule.says)
    if len(fired) > 1:
        ids = " and ".join(r.id for r in fired)
        return (
            f"bridge: this command meets rules {ids}, and a command carries one confirm: run its parts as separate "
            f"commands.\n{request}"
        )
    if confirm is None:
        return request
    from bridge.classifier import scrub  # loads urllib, which few hooks need

    reason = scrub(confirm[1])
    if problem := _find_confirm_problem(rule, confirm[0], reason, session):
        return f"{problem}\n{request}"
    # The command itself is not logged: its credentials (helm --kube-token x) pass the scrub.
    matched = next(
        (p for w, prof in lines if (p := _find_matched_pattern(rule, w, config, prof))), "|".join(rule.tools)
    )
    append_confirm({"session": session, "id": rule.id, "match": matched, "reason": reason})
    return None


def _list_rule_lines(command: str) -> list[tuple[list[str], str]]:
    """The single commands the rule list reads, each with the AWS_PROFILE it runs with. The command's own segments
    keep what the guard's lines leave out: an env run with nothing to run (env | sort, sudo env) and the file of an
    input redirection (cat < .env)."""
    prefixes: list[list[str]] = []
    redirections: list[list[str]] = []
    own: list[tuple[list[str], str]] = []
    exported = ""
    segments = segment_command(command, prefixes=prefixes, redirections=redirections)
    # Unbalanced quotes give no segments, though prefixes and redirections read before them stay listed.
    for (words, _), prefix, redirected in zip(segments, prefixes, redirections, strict=bool(segments)):
        # Only a prefix or an export operand sets the profile, never an argument (--value AWS_PROFILE=dev).
        assigned = [*prefix, *(words[1:] if words[:1] == ["export"] else [])]
        sets = [w.partition("=")[2] for w in assigned if w.startswith("AWS_PROFILE=")]
        if words[:1] == ["export"] and sets:
            exported = sets[-1]
        profile = sets[-1] if sets else exported
        files = list_input_files(redirected)
        # After --, an input file is read as an argument, never as a flag (git commit -m x < --allow-empty).
        run = [*prefix, *words]
        envs = [at for at, w in enumerate(run) if os.path.basename(w) == "env"]
        own.append((_drop_command_prefix(words) or (["env", *run[envs[-1] + 1 :]] if envs else []), profile))
        if own[-1][0] and files:
            own[-1] = ([*own[-1][0], "--", *files], profile)
    inner = [(words, exported) for line, _ in list(_list_command_lines(command))[1:] for words, _ in line]
    return [(words, profile) for words, profile in (*own, *inner) if words]


def _find_matched_pattern(rule: CommandRule, words: list[str], config: Config, aws_profile: str = "") -> str | None:
    """The rule's pattern this command meets. A pattern is a program, its subcommand words, its flags and globs: the
    subcommand words are the command's first positional words, each flag is one of its own flags, not an option's
    value (git commit -m --allow-empty), and the globs (.env*) match later positional words, in order, or their file
    names."""
    program = os.path.basename(words[0]).casefold()
    if program == "aws":
        positional = [w.casefold() for w in _list_aws_positionals(words[1:], limit=None)]
        flags = {w.split("=", 1)[0].casefold() for w in words[1:] if w.startswith("-")}
    else:
        positional, flags = _split_rule_args(words[1:], _RULE_VALUE_OPTIONS.get(program, frozenset()))
    if "--help" in flags or ("-h" in flags and program != "grep"):
        return None
    if program == "cut":
        fields = _option_value(words[1:], "--fields") or _option_value(words[1:], "-f")
        fields = fields or next((w[2:] for w in words[1:] if w.startswith("-f") and len(w) > 2), "")
        if fields.strip("1,"):
            flags.add("-f2")  # any field past the first, the value of NAME=value: -f 2, -f2-, --fields=1,2
    for pattern in rule.match:
        first, *rest = pattern.casefold().split()
        named = [w for w in rest if not w.startswith("-")]
        subcommand = list(takewhile(lambda w: "*" not in w, named))
        later = iter(positional[len(subcommand) :])
        if (
            program == first
            and positional[: len(subcommand)] == subcommand
            and all(w in flags for w in rest if w.startswith("-"))
            and all(any(_matches_glob(w, glob) for w in later) for glob in named[len(subcommand) :])
        ):
            break
    else:
        return None
    if rule.id == "R1j" and (prints_no_value(program, words[1:]) or reads_only_example_files(words[1:])):
        return None
    if rule.context != "prod":
        return pattern
    if program == "aws":
        context, prod = _option_value(words[1:], "--profile") or aws_profile, config.prod_aws_profiles
    else:
        context = _option_value(words[1:], "--kube-context") or _option_value(words[1:], "--context") or ""
        prod = config.prod_kube_contexts
    return pattern if any(fnmatch.fnmatchcase(context, p) for p in prod) else None


def _matches_glob(word: str, glob: str) -> bool:
    return fnmatch.fnmatchcase(word, glob) or fnmatch.fnmatchcase(os.path.basename(word), glob)


def _split_rule_args(args: list[str], value_options: frozenset[str]) -> tuple[list[str], set[str]]:
    """The positional words and the flag names (before any =), in lowercase."""
    positional: list[str] = []
    flags: set[str] = set()
    at = 0
    while at < len(args):
        arg = args[at]
        if arg == "--":
            positional += [a.casefold() for a in args[at + 1 :]]
            break
        if arg.startswith("-") and len(arg) > 1:
            flags.add(arg.split("=", 1)[0].casefold())
            at += 2 if arg in value_options else 1
            continue
        positional.append(arg.casefold())
        at += 1
    return positional, flags


def _read_confirm(command: str) -> tuple[str, str] | None:
    """The rule id and reason of a BRIDGE_CONFIRM='<id>: <reason>' before a command."""
    prefixes: list[list[str]] = []
    segment_command(command, prefixes=prefixes)
    for word in (w for words in prefixes for w in words):
        if word.startswith(f"{CONFIRM_ENV}="):
            rule_id, colon, reason = word.removeprefix(f"{CONFIRM_ENV}=").partition(":")
            return (rule_id.strip(), " ".join(reason.split())) if colon else ("", " ".join(rule_id.split()))
    return None


def _find_confirm_problem(rule: CommandRule, rule_id: str, reason: str, session: str) -> str | None:
    def plain(text: str) -> str:
        return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())

    if rule_id != rule.id:
        return f"bridge: the confirm names {rule_id or 'no rule'}, but the rule to confirm is {rule.id}."
    if len(reason.split()) < MIN_REASON_WORDS:
        return f"bridge: the reason has fewer than {MIN_REASON_WORDS} words: say what you checked and what you found."
    if plain(reason) == plain(rule.says):
        return "bridge: the reason repeats the rule: say what you checked and what you found."
    given = [e for e in read_confirms(session) if "reason" in e]
    if given and plain(str(given[-1]["reason"])) == plain(reason):
        return "bridge: the reason is the one of your previous confirm: say what you checked for this command."
    return None


def _asks_help(program: str, all_args: list[str]) -> bool:
    """--help or -h before any --, or aws's own help word: the command prints help and runs nothing."""
    args = all_args[: all_args.index("--")] if "--" in all_args else all_args
    return "--help" in args or "-h" in args or (program == "aws" and "help" in args)


def _map_command_to_rule_refusal(program: str, all_args: list[str], config: Config, depth: int = 0) -> str | None:
    if typed := _map_typed_to_refusal(program, all_args, config, depth):
        return typed
    if program in ("kubectl", "helm"):
        split = all_args.index("--") if "--" in all_args else len(all_args)
        args = all_args[:split]
        positional = _list_positionals(args, limit=None)
        first = positional[0] if positional else ""
        if program == "kubectl" and first == "get":
            # After --, kubectl get reads resources, not a command.
            resources = [*positional[1:], *all_args[split + 1 :]]
            values = _read_output_format(args).split("=", 1)[0] not in _SAFE_OUTPUTS
            if (values and _names_secret(resources)) or _is_secrets_path(_option_value(args, "--raw") or ""):
                return _SECRET_VALUES
        reads = _PROD_KUBECTL_READS if program == "kubectl" else _PROD_HELM_READS
        is_read = first in reads or (program == "kubectl" and positional[:2] in _PROD_KUBECTL_SUBCOMMAND_READS)
        if is_read or not config.prod_kube_contexts:
            return None
        context = _option_value(args, "--kube-context" if program == "helm" else "--context") or ""
        if "$" in context or "`" in context:
            return _UNREAD_CONTEXT.format(program=program, verb=first, context=context)
        if not any(fnmatch.fnmatchcase(context, pattern) for pattern in config.prod_kube_contexts):
            return None
        # After --, words are resources but for a verb that runs them as a command in a container.
        tail = all_args[split + 1 :] if first not in _KUBECTL_CONTAINER_RUNS else []
        if program == "kubectl":
            positional = _list_positionals(args, limit=None, value_options=_KUBECTL_DEPLOY_VALUE_OPTIONS)
        # A word the shell fills in can carry its own -n, and kubectl and helm keep the last one.
        filled = any("$" in word or "`" in word for word in all_args)
        writable = config.prod_kube_writable_namespaces
        if not filled and _is_writable_namespace(program, [*positional, *tail], args, writable):
            return None
        other = _PROD_OWNER_RUNS if config.autonomy_for("prod_writes") == "never" else _PROD_CARD
        return _PROD_VERB.format(
            context=context,
            program=program,
            verb=first,
            writable=_PROD_WRITABLE.format(namespaces=", ".join(writable)) if writable else "",
            other_writes=other.format(
                assistant=config.assistant_handle, owner=config.owner_name, owner_at_start=config.owner_name_at_start
            ),
        )
    if program == "claude":
        positional = _list_claude_positionals(all_args)
        if positional[:1] == ["logout"] or positional[:2] == ["auth", "logout"]:
            return _CLAUDE_LOGIN.format(what="log Claude out")
    if program == "security":
        subcommand = next((a for a in all_args if not a.startswith("-")), "")
        if "password" in subcommand and any("claude" in a.lower() for a in all_args):
            return _CLAUDE_LOGIN.format(what="read or change Claude's keychain entry")
    if program == "aws":
        operation = _list_aws_positionals(all_args)
        if operation[:1] == ["iam"] and operation[1:2] and operation[1].startswith("simulate-"):
            return _PERMISSION_PROBE
    if program == "gh":
        return _map_gh_to_refusal(all_args, config)
    return None


_ADMIN_RIGHTS = (
    "bridge: {what} can use the owner's admin rights to get past the repository's merge rules, and the owner's "
    "rule is that no one uses them until the owner asks. Merge with a plain `gh pr merge <number>` once the PR meets "
    "the rules; if it cannot, send {assistant} the exact command for a card, and the owner runs it by hand."
)
# merge-async, the only way GitHub merges a stacked PR, is judged by the merge rules like `gh pr merge`.
_API_MERGE_RE = re.compile(r"(?:^|/)repos/[^/\s]+/[^/\s]+/pulls/[^/\s]+/merge(?!-async)")
_API_RULES_RE = re.compile(
    r"(?:^|/)(?:repos/[^/\s]+/[^/\s]+|orgs/[^/\s]+)/(?:rulesets|branches/\S+/protection)(?:[/?]|$)"
)
_GRAPHQL_ADMIN_RE = re.compile(r"mergePullRequest|(?:create|update|delete)\w*(?:Ruleset|BranchProtectionRule)", re.I)


_RUN_WATCH = (
    "bridge: gh run watch asks GitHub every 3 s unless told otherwise, and every session on the account shares the "
    "API's hourly limit. Pass --interval 60 or more, or check `gh pr checks <number>` every 5 minutes."
)


# Options of gh, gh pr merge and gh run watch that take a value: the value is not read as a flag or a subcommand.
_GH_VALUE_OPTIONS = frozenset({
    "-R", "--repo", "-t", "--subject", "-b", "--body", "-F", "--body-file", "--match-head-commit", "-A",
    "--author-email", "-c", "--comment", "-i", "--interval",
})  # fmt: skip
_GH_VALUE_LETTERS = frozenset("RtbFAci")


def _map_gh_to_refusal(args: list[str], config: Config) -> str | None:
    """gh pr merge --admin, a merge through the API (which an admin token gets past the rules with, as --admin does),
    a ruleset or branch protection write, and gh run watch polling faster than once a minute."""
    positional, options = _split_gh_args(args)
    words = [word for _, word in positional[:2]]
    if words == ["run", "watch"]:
        values = [value for name, value in options if name in ("-i", "--interval")]
        interval = values[-1] if values else None
        return None if interval is not None and interval.isdigit() and int(interval) >= 60 else _RUN_WATCH
    what = None
    admin = [value for name, value in options if name == "--admin"]
    if words == ["pr", "merge"] and admin and (admin[-1] is None or admin[-1].lower() not in ("false", "f", "0")):
        what = "gh pr merge --admin"
    elif words[:1] == ["api"]:
        method, fields, path, _ = parse_gh_api_args(args[positional[0][0] + 1 :])
        if path.strip("/") == "graphql" and _GRAPHQL_ADMIN_RE.search(" ".join(value for _, value in fields)):
            what = "this GraphQL mutation"
        elif method not in ("GET", "HEAD") and _API_MERGE_RE.search(path):
            what = "a merge through gh api"
        elif method not in ("GET", "HEAD") and _API_RULES_RE.search(path):
            what = "a ruleset or branch protection change"
    return _ADMIN_RIGHTS.format(what=what, assistant=config.assistant_handle) if what else None


def find_rerun_failed_refusal(
    command: str,
    cwd: str | None,
    refusals: Mapping[str, str],
    read_repo: RepoReader,
    env: Mapping[str, str],
    home: str | None = None,
) -> str | None:
    """The configured message for a gh run rerun of failed jobs or one job in a repo of refusals. The repo is -R (a
    $NAME set earlier in the command read through), else GH_REPO, else the checkout's only GitHub remote; a repo it
    cannot tell passes, as does a command that names GH_HOST, or GH_REPO or GIT_DIR when no -R is given."""
    messages = {repo.lower(): message for repo, message in refusals.items()}
    prefixes: list[list[str]] = []
    found = list_commands_with_directory(command, cwd, home, prefixes) if messages else []
    variables: dict[str, str] = {}
    for (words, directory, _), dropped in zip(found, prefixes, strict=True):
        if not words or words[0] == "export":
            variables |= {m[1]: m[2] for w in dropped + words[1:] if (m := _ASSIGNMENT_RE.fullmatch(w))}
        if not words or os.path.basename(words[0]) != "gh" or _asks_help("gh", words[1:]):
            continue
        positional, options = _split_gh_args(words[1:])
        failed_values = [(v or "true").lower() not in ("false", "f", "0") for name, v in options if name == "--failed"]
        # -j and --job take the job id, the next word when not attached; gh reruns the whole run for an empty one.
        one_job = any(
            (name in ("-j", "--job") and value != "") or (name.startswith("-j") and len(name) > 2)
            for name, value in options
        )
        if [word for _, word in positional[:2]] != ["run", "rerun"] or not (one_job or failed_values[-1:] == [True]):
            continue
        assigned_gh_repos = [w.split("=", 1)[1] for w in dropped if w.startswith("GH_REPO=")]
        repos = [value for name, value in options if name in ("-R", "--repo") and value]
        # An export, unset or prefix of these anywhere in the command may change what gh reads: no guess then.
        repo_env_changed = any(REPO_ENV_RE.match(w) and not w.startswith("GH_REPO=") for w in dropped) or (
            "GH_HOST" in command
            or "GH_HOST" in env
            or (not repos and not assigned_gh_repos and re.search(r"GH_REPO|GIT_DIR|GIT_WORK_TREE", command))
            or (not repos and not assigned_gh_repos and ("GIT_DIR" in env or "GIT_WORK_TREE" in env))
        )
        if repo_env_changed or "-C" in dropped or any(w.startswith("--chdir") for w in dropped):
            continue
        repo = repos[-1] if repos else (assigned_gh_repos[-1] if assigned_gh_repos else env.get("GH_REPO")) or None
        if repo and repo.startswith("$"):
            repo = variables.get(repo.lstrip("$").strip("{}"), repo)
        if repo is None and directory is None:
            continue
        if repo is None and (facts := read_repo(directory or "")):
            github_repos = {remote for remote in facts.remotes.values() if remote}
            repo = next(iter(github_repos)) if len(github_repos) == 1 else None
        repo = (repo or "").lower().removeprefix("https://").removeprefix("github.com/").rstrip("/")
        if message := messages.get(repo):
            return message
    return None


def _split_gh_args(args: list[str]) -> tuple[list[tuple[int, str]], list[tuple[str, str | None]]]:
    """Positional words with their index, and options with their value (None for a bare flag), as pflag reads them;
    everything after -- is positional."""
    positional: list[tuple[int, str]] = []
    options: list[tuple[str, str | None]] = []
    at = 0
    while at < len(args):
        arg = args[at]
        name, eq, value = arg.partition("=")
        letter, attached = read_short_cluster(arg, _GH_VALUE_LETTERS)
        if arg == "--":
            positional += [(rest, args[rest]) for rest in range(at + 1, len(args))]
            break
        if arg in _GH_VALUE_OPTIONS or (letter is not None and attached is None):
            options.append((arg if letter is None else "-" + letter, args[at + 1] if at + 1 < len(args) else ""))
            at += 1
        elif letter is not None:
            options.append(("-" + letter, attached))
        elif arg.startswith("-") and len(arg) > 1:
            options.append((name, value if eq else None))
        else:
            positional.append((at, arg))
        at += 1
    return positional, options


def _is_writable_namespace(program: str, positional: list[str], args: list[str], patterns: tuple[str, ...]) -> bool:
    """Every namespace the command names is a literal one the patterns match, and the command is a deploy."""
    namespaces = _list_namespaces(args)
    if not patterns or not namespaces:
        return False
    if not all(
        _NAMESPACE_NAME_RE.fullmatch(ns) and any(fnmatch.fnmatchcase(ns, p) for p in patterns) for ns in namespaces
    ):
        return False
    return positional[0] in _HELM_DEPLOYS if program == "helm" else _is_kubectl_deploy(positional, args)


def _is_kubectl_deploy(positional: list[str], args: list[str]) -> bool:
    """apply -f without --prune, delete pod <names>, or a rollout, scale or set on deployments, statefulsets or
    daemonsets only; never --raw, and a file only for apply."""
    short = [a[1:] for a in args if a.startswith("-") and not a.startswith("--")]
    files = any(a.startswith("--filename") for a in args) or any("f" in letters for letters in short)
    kustomized = any(a.startswith("--kustomize") for a in args) or any("k" in letters for letters in short)
    if kustomized or _option_value(args, "--raw") is not None or any(a.startswith("--prune") for a in args):
        return False
    verb, operands = positional[0], positional[1:]
    if verb == "apply":
        return files and not operands
    if files:
        return False
    if verb == "delete":
        return bool(operands) and operands[0] in _POD_KINDS and not any("/" in w or "," in w for w in operands[1:])
    for words in _WORKLOAD_VERBS:
        if positional[: len(words)] == words:
            # set image and set env take container=image, KEY=value and KEY- after the targets.
            targets = [w for w in positional[len(words) :] if "=" not in w and not w.endswith("-")]
            return bool(targets) and _names_workloads(targets)
    return False


def _names_workloads(targets: list[str]) -> bool:
    """kind/name words, or a kind then names; the kind exact, with only the apps group."""
    if "/" in targets[0]:
        return all(_is_workload_kind(kind) and name for kind, _, name in (w.partition("/") for w in targets))
    return _is_workload_kind(targets[0]) and len(targets) > 1 and not any("/" in w for w in targets[1:])


def _is_workload_kind(kind: str) -> bool:
    return kind.removesuffix(".apps") in _WORKLOAD_KINDS


def _list_namespaces(args: list[str]) -> list[str] | None:
    """Each -n/--namespace value in any spelling (-n x, -nx, -n=x, --namespace=x); None when it asks for all."""
    found: list[str] = []
    at = 0
    while at < len(args):
        arg = args[at]
        letter, attached = read_short_cluster(arg, _CLUSTER_VALUE_LETTERS)
        flags = arg[1 : arg.index(letter, 1)] if letter else arg[1:]
        if arg.startswith("--all-namespaces") or (arg.startswith("-") and not arg.startswith("--") and "A" in flags):
            return None
        if arg == "--namespace" or (letter == "n" and attached is None):
            found.append(args[at + 1] if at + 1 < len(args) else "")
        elif arg.startswith("--namespace="):
            found.append(arg.removeprefix("--namespace="))
        elif letter == "n" and attached is not None:
            found.append(attached)
        at += 2 if arg in _CLUSTER_VALUE_OPTIONS or (letter is not None and attached is None) else 1
    return found


def _list_aws_positionals(args: list[str], limit: int | None = 2) -> list[str]:
    """aws's service and operation, or with no limit every positional word: its options take a value, but for these
    flags."""
    found: list[str] = []
    at = 0
    while at < len(args) and (limit is None or len(found) < limit):
        if args[at].startswith("-") and args[at] != "-":
            at += 1 if args[at] in _AWS_BOOLEANS or "=" in args[at] else 2
        else:
            found.append(args[at])
            at += 1
    return found


def _is_secrets_path(path: str) -> bool:
    """An API path that lists or reads Secrets: a segment secrets that is a resource, not a namespace's name."""
    segments = path.split("?", 1)[0].strip("/").split("/")
    return any(seg == "secrets" and (at == 0 or segments[at - 1] != "namespaces") for at, seg in enumerate(segments))


def _list_claude_positionals(args: list[str]) -> list[str]:
    """Claude's subcommand words; none with -p, where the word is a prompt."""
    found: list[str] = []
    at = 0
    while at < len(args):
        arg = args[at]
        if arg in ("-p", "--print"):
            return []
        if arg.startswith("-"):
            optional = arg in _CLAUDE_OPTIONAL_VALUE_OPTIONS and at + 1 < len(args) and not args[at + 1].startswith("-")
            at += 2 if arg in _CLAUDE_VALUE_OPTIONS or optional else 1
        else:
            found.append(arg)
            at += 1
    return found


def _list_typed_words(program: str, args: list[str]) -> list[str]:
    """The words agtermctl or tmux send-keys types into a tab; the tab gets them joined with nothing between."""
    if program == "agtermctl":
        value_options = _AGTERM_VALUE_OPTIONS
    elif program == "tmux" and {"send-keys", "send"} & set(args):
        value_options = _TMUX_SEND_VALUE_OPTIONS
    else:
        return []
    typed: list[str] = []
    at = 0
    while at < len(args):
        if args[at].startswith("-") and args[at] != "-":
            at += 2 if args[at] in value_options else 1
        else:
            typed.append(args[at])
            at += 1
    return typed


def list_agent_typing(command: str, own_session: str | None) -> list[tuple[str | None, str | None, str]]:
    """(agterm session, pane id, text) of each agtermctl session type in the command; the session is None when the
    command does not name one this hook can read. Text from stdin is not seen, and tmux targets are not tabs."""
    found: list[tuple[str | None, str | None, str]] = []
    if "agtermctl" not in command:
        return found
    # The lexer takes the redirections out while it still knows what was quoted: '<b>hi</b>' is text.
    for tokens, _ in segment_command(command, redirections=[]):
        words = _drop_timeout(_drop_command_prefix(tokens))
        if not words or os.path.basename(words[0]) != "agtermctl":
            continue
        args = words[1:]
        typed = _list_typed_words("agtermctl", args)
        if typed[:2] != ["session", "type"] or "--stdin" in args:
            continue
        target = _read_option_value(args, "--target")
        if target in ("$AGTERM_SESSION_ID", "${AGTERM_SESSION_ID}"):
            target = own_session
        pane = _read_option_value(args, "--pane-id")
        known = [None if value is None or "$" in value else value for value in (target, pane)]
        # --pane left|right|scratch picks a pane by place, which the database does not know.
        if _read_option_value(args, "--pane") is None or known[1] is not None:
            found.append((known[0], known[1], "".join(typed[2:])))
    return found


def _read_option_value(args: list[str], option: str) -> str | None:
    for at, arg in enumerate(args):
        if arg == option and at + 1 < len(args):
            return args[at + 1]
        if arg.startswith(f"{option}="):
            return arg.removeprefix(f"{option}=")
    return None


def record_typing_that_ran(conn: sqlite3.Connection, payload: dict[str, object], env: Mapping[str, str]) -> None:
    """At PostToolUse, which a Bash command reaches only when it exited 0, so a refused, failed or interrupted one
    records nothing. A compound command that succeeded is taken as a whole: a branch it skipped still counts."""
    raw_input = payload.get("tool_input")
    command = cast(dict[str, object], raw_input).get("command") if isinstance(raw_input, dict) else None
    response = payload.get("tool_response")
    interrupted = isinstance(response, dict) and bool(cast(dict[str, object], response).get("interrupted"))
    if payload.get("tool_name") != "Bash" or not isinstance(command, str) or interrupted:
        return
    if typed := list_agent_typing(command, env.get("AGTERM_SESSION_ID")):
        try:
            record_agent_typing(conn, typed, now_ms())
        except sqlite3.OperationalError:
            log_error("hook PostToolUse", f"agent typing not recorded: {traceback.format_exc(limit=1)}")


def _map_typed_to_refusal(program: str, args: list[str], config: Config, depth: int) -> str | None:
    typed = _list_typed_words(program, args)
    starts = ["".join(typed[start:]).lstrip() for start in range(len(typed))]
    if any(start.startswith("/logout") for start in starts):
        return _CLAUDE_LOGIN.format(what="type /logout into a tab")
    if any(start.startswith("!") for start in starts):
        return _TYPED_SHELL
    if depth >= 2:
        return None
    # A shell tab runs what is typed, so it is read as a command from each word on; key names read as extra words.
    words = [word.strip() for word in typed]
    return next(
        (r for start in range(len(words)) if (r := find_rule_refusal(" ".join(words[start:]), config, depth + 1))), None
    )


def _map_container_run_to_command(program: str, all_args: list[str]) -> str | None:
    """The command line kubectl exec, debug or run starts in a container after --, quoted back for the shell."""
    if program != "kubectl" or "--" not in all_args:
        return None
    split = all_args.index("--")
    positional = _list_positionals(all_args[:split], limit=1)
    if positional[:1] != [] and positional[0] in _KUBECTL_CONTAINER_RUNS and all_args[split + 1 :]:
        return " ".join("'" + word.replace("'", "'\\''") + "'" for word in all_args[split + 1 :])
    return None


def _name_apply(program: str, all_args: list[str]) -> str | None:
    """A command that creates a secret or applies to a cluster, as the refusal names it; None for any other."""
    if program not in ("kubectl", "helm"):
        return None
    args = all_args[: all_args.index("--")] if "--" in all_args else all_args
    positional = _list_positionals(args)
    if program == "kubectl" and (positional[:1] == ["apply"] or positional[:2] == ["create", "secret"]):
        return f"kubectl {' '.join(positional[:2]) if positional[0] == 'create' else 'apply'}"
    if program == "helm" and positional[:1] in (["upgrade"], ["install"]):
        return f"helm {positional[0]}"
    return None


def _names_secret(positional: list[str]) -> bool:
    """The resource type kubectl get reads: secret, secrets.v1, configmap,secret, or a type/name such as secret/web
    anywhere; a resource merely named secret is not one."""
    if not positional:
        return False
    items = [*positional[0].split(","), *(word for word in positional[1:] if "/" in word)]
    return any(item.split("/", 1)[0].split(".", 1)[0].lower() in ("secret", "secrets") for item in items)


def _read_output_format(args: list[str]) -> str:
    """The last -o/--output value in any of its spellings (-o yaml, -oyaml, -o=yaml, -Aoyaml, --output=yaml); a
    --template alone prints as go-template."""
    found = ""
    at = 0
    while at < len(args):
        arg = args[at]
        letter, attached = read_short_cluster(arg, _CLUSTER_VALUE_LETTERS)
        if arg == "--output" or (letter == "o" and attached is None):
            found = args[at + 1] if at + 1 < len(args) else ""
        elif letter == "o" and attached is not None:
            found = attached
        elif arg.startswith("--output="):
            found = arg.removeprefix("--output=")
        elif (arg == "--template" or arg.startswith("--template=")) and not found:
            found = "go-template"
        at += 2 if arg in _CLUSTER_VALUE_OPTIONS or (letter is not None and attached is None) else 1
    return found


def _list_positionals(
    args: list[str], limit: int | None = 3, value_options: frozenset[str] = _CLUSTER_VALUE_OPTIONS
) -> list[str]:
    found: list[str] = []
    at = 0
    while at < len(args) and (limit is None or len(found) < limit):
        arg = args[at]
        if arg.startswith("-"):
            before_verb = (
                not found
                and "=" not in arg
                and arg not in _CLUSTER_ROOT_BOOLEANS
                and (arg.startswith("--") or len(arg) == 2)
            )
            letter, attached = read_short_cluster(arg, _CLUSTER_VALUE_LETTERS)
            takes = arg in value_options or before_verb or (letter is not None and attached is None)
            at += 2 if takes else 1
        else:
            found.append(args[at])
            at += 1
    return found


def _option_value(args: list[str], option: str) -> str | None:
    """The value the last --option or --option=value gives, as the tool reads it; None when absent."""
    value: str | None = None
    at = 0
    while at < len(args):
        arg = args[at]
        if arg == option:
            value = args[at + 1] if at + 1 < len(args) else ""
            at += 2
            continue
        if arg.startswith(option + "="):
            value = arg[len(option) + 1 :]
        at += 1 + (arg in _CLUSTER_VALUE_OPTIONS)
    return value


def _is_on(args: list[str], flag: str) -> bool:
    """A boolean flag's last setting: --flag or --flag=true and the like turn it on."""
    on = False
    at = 0
    while at < len(args):
        arg = args[at]
        if arg == flag:
            on = True
        elif arg.startswith(flag + "="):
            on = arg[len(flag) + 1 :].lower() in ("true", "1", "t")
        at += 1 + (arg in _CLUSTER_VALUE_OPTIONS)
    return on


def _drop_command_prefix(tokens: list[str]) -> list[str]:
    at = 0
    while at < len(tokens) and tokens[at] in SHELL_KEYWORDS:
        at += 1
    if at < len(tokens) and tokens[at] == "sudo":
        at += 1
        while at < len(tokens) and tokens[at].startswith("-"):
            at += 2 if tokens[at] in _SUDO_VALUE_OPTIONS else 1
    return strip_prefixes(tokens[at:]) if at else tokens


def _program_of(tokens: list[str]) -> str:
    words = _drop_command_prefix(tokens)
    return os.path.basename(words[0]) if words else ""


def _xargs_program(words: list[str]) -> str:
    at = 1
    while at < len(words) and words[at].startswith("-"):
        at += 2 if words[at] in _XARGS_VALUE_OPTIONS else 1
    return os.path.basename(words[at]) if at < len(words) else ""


_CHECKERS = frozenset({
    "pre-commit", "pytest", "ruff", "mypy", "pyright", "tox", "nox", "jest", "vitest", "eslint", "tsc", "make",
})  # fmt: skip
_RUNNERS = frozenset({"npm", "pnpm", "yarn", "go", "cargo"})
_RUNNER_CHECKS = frozenset({"test", "lint", "check", "typecheck", "vet", "clippy"})
_FILTERS = frozenset({"grep", "egrep", "rg", "tail", "head", "sed", "awk", "cut", "sort", "uniq", "wc", "tee", "less"})


def find_hidden_exit_code_note(command: str) -> str | None:
    """A test, lint, pre-commit or commit run piped into a filter reports the filter's exit code: a failed check reads
    as passed. Not refused, since the output is often all that is wanted; the note says how to keep the real code."""
    if _keeps_pipe_status(command):
        return None
    segments = segment_command(command)
    for index in range(1, len(segments)):
        tokens, joined_by = segments[index]
        if joined_by not in ("|", "|&") or _program_of(tokens) not in _FILTERS:
            continue
        # A subshell's ) leaves a segment of nothing or only redirections between the checker and the pipe.
        before: list[str] = next(
            (
                t
                for t, j in reversed(segments[:index])
                if t and not (j == ")" and all(_REDIRECT_RE.match(w) for w in t))
            ),
            list[str](),
        )
        checker = _map_tokens_to_checker(_drop_command_prefix(before))
        if checker:
            return (
                f"bridge: {checker}'s exit code is lost in this pipe: the shell reports the last command's, so a "
                f"failed {checker} reads as passed. Add 'set -o pipefail; ' at the start, or check "
                "${PIPESTATUS[0]} (bash) / ${pipestatus[1]} (zsh), before calling it passed."
            )
    return None


_CAPTURE_FILTERS = frozenset({"tee", "tail", "head"})
_STATUS_READ_RE = re.compile(r"\$\?|\$\{\?\}")
_SHELL_PROGRAMS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_SCRIPT_READ_LIMIT = 64_000


def _keeps_pipe_status(text: str) -> bool:
    return bool(_KEEPS_EXIT_CODE_RE.search(text)) and not re.search(r"set\s+\+o\s+pipefail", text)


def _find_capture_pipe_ends(segments: list[tuple[list[str], str]]) -> list[int]:
    """The index of each segment that ends a pipeline in tee, tail or head, whose status the shell reports."""
    return [
        index
        for index, (tokens, joined_by) in enumerate(segments)
        if joined_by in ("|", "|&")
        and _program_of(tokens) in _CAPTURE_FILTERS
        and not (index + 1 < len(segments) and segments[index + 1][1] in ("|", "|&"))
    ]


def _has_captured_pipe(script: str) -> bool:
    """Whether the script pipes a command's output with its errors (2>&1 or |&) into tee, tail or head: a capture of
    the command's result. A pipe of plain data into awk or grep is not."""
    redirections: list[list[str]] = []
    segments = segment_command(script, redirections=redirections)
    return any(
        joined_by in ("|", "|&")
        and _program_of(tokens) in _CAPTURE_FILTERS
        and (joined_by == "|&" or "2>&1" in redirections[index - 1])
        for index, (tokens, joined_by) in enumerate(segments)
        if index
    )


def find_lost_status_read_note(command: str) -> str | None:
    """A pipeline ending in tee, tail or head, then a read of $? right after it: the filter's status."""
    if _keeps_pipe_status(command):
        return None
    prefixes: list[list[str]] = []
    segments = segment_command(command, prefixes=prefixes)
    ends = _find_capture_pipe_ends(segments)
    if not ends:
        return None
    for end in ends:
        after = end + 1
        while after < len(segments) and not segments[after][0] and not prefixes[after]:
            after += 1
        if after < len(segments) and any(
            _STATUS_READ_RE.search(word) for word in [*segments[after][0], *prefixes[after]]
        ):
            return (
                "bridge: $? here is the last pipe stage's status (tee, tail, head...), not the command's: a failure "
                "reads as 0. Add 'set -o pipefail; ' at the start, or read ${PIPESTATUS[0]} (bash) / "
                "${pipestatus[1]} (zsh)."
            )
    return None


def _find_script_path(tokens: list[str]) -> str | None:
    words = _drop_command_prefix(tokens)
    if not words:
        return None
    if os.path.basename(words[0]) in _SHELL_PROGRAMS:
        return next((w for w in words[1:] if not w.startswith("-")), None)
    return words[0] if words[0].endswith(".sh") and "/" in words[0] else None


def find_lost_status_script_note(command: str, cwd: str | None) -> str | None:
    """A shell script the command runs that pipes into a filter and never keeps the pipe's status."""
    for tokens, _ in segment_command(command):
        path = _find_script_path(tokens)
        if not path or not path.endswith(".sh"):
            continue
        script = os.path.join(cwd or "", os.path.expanduser(path))
        try:
            if not stat.S_ISREG(os.stat(script).st_mode):
                continue
            with open(script, encoding="utf-8", errors="replace") as handle:
                text = handle.read(_SCRIPT_READ_LIMIT)
        except OSError:
            continue
        if _keeps_pipe_status(text) or not _has_captured_pipe(text):
            continue
        return (
            f"bridge: {os.path.basename(path)} pipes a command into tee, tail or similar without 'set -o pipefail': "
            "a failing command there reads as success. Put 'set -o pipefail' at the top of the script."
        )
    return None


_REDIRECT_RE = re.compile(r"^\d*(?:[<>]|&>)")
_BARE_REDIRECT_RE = re.compile(r"\d*(?:<<-?|<<<|>>|>\||<>|[<>]&?|&>>?)")
_KEEPS_EXIT_CODE_RE = re.compile(
    r"(?:\bset[ \t]+(?:[-+]?\w+[ \t]+)*-\w*o\w*[ \t]+pipefail|setopt\s+pipefail|pipestatus)", re.I
)
_RUNNER_VALUE_OPTIONS = frozenset({
    "--project", "--python", "-p", "--with", "--directory", "--package", "--group", "--extra", "--env-file", "--index",
    "--from",
})  # fmt: skip


def _map_tokens_to_checker(words: list[str]) -> str | None:
    words = _strip_runner(words)
    program = os.path.basename(words[0]) if words else ""
    if program in _CHECKERS:
        return program
    if program == "git" and "commit" in words[1:6]:
        return "git commit"
    if program in _RUNNERS and len(words) > 1:
        task = words[2] if words[1] == "run" and len(words) > 2 else words[1]
        if task in _RUNNER_CHECKS:
            return f"{program} {task}"
    return None


def handle_pre_tool_use(
    conn: sqlite3.Connection,
    payload: dict[str, object],
    config: Config,
    host_checkout: HostRepoReader | None = None,
    env: Mapping[str, str] | None = None,
    scripts: object = None,
) -> str:
    """scripts: the shell scripts a worker host's command runs, as gbridge read them ({path, text} each)."""
    if script_refusal := find_host_script_refusal(scripts):
        return _deny(script_refusal)
    raw_input = payload.get("tool_input")
    command = cast(dict[str, object], raw_input).get("command") if isinstance(raw_input, dict) else None
    bash = payload.get("tool_name") == "Bash" and isinstance(command, str)
    # A rule in code speaks first, and its card waiver is the owner's word on that exact command.
    if not (bash and find_rule_refusal(cast(str, command), config)) and (
        listed := find_command_rule_refusal(payload, config)
    ):
        return _deny(listed)
    decision = _check_pre_tool_use(conn, payload, config, host_checkout, env)
    if decision or not bash or not isinstance(command, str):
        return decision
    session = _str(payload, "session_id")
    cwd = _str(payload, "cwd")
    lost_status_note = find_lost_status_read_note(command) or (
        find_lost_status_script_note(command, cwd) if host_checkout is None else None
    )
    notes = {"pipe": None if lost_status_note else find_hidden_exit_code_note(command)}
    if host_checkout is None and config.heavy_job_load_per_core and (job := find_heavy_job(command)):
        notes["load"] = find_load_note(conn, config, job, session)
    text = "\n".join(
        n
        for n in [lost_status_note, *(n for hint, n in notes.items() if n and _take_first_hint(conn, hint, session))]
        if n
    )
    return _note(text) if text else ""


def _take_first_hint(conn: sqlite3.Connection, hint: str, conversation_id: str | None) -> bool:
    """Whether this session has not had the hint yet, now recorded. No while the database is busy: a later command
    brings it."""
    if not conversation_id:
        return True
    try:
        added = conn.execute(
            "INSERT OR IGNORE INTO signal_posts (key, message_id, posted_at) VALUES (?, 0, ?)",
            (f"hint:{hint}:{conversation_id}", time.time_ns() // 1_000_000),
        )
    except sqlite3.OperationalError:
        return False
    return added.rowcount == 1


def find_host_script_refusal(scripts: object) -> str | None:
    """The guard reads only a command's own text, so gbridge sends the scripts it runs that name a push or 🤖."""
    for script in cast(list[object], scripts) if isinstance(scripts, list) else []:
        fields = cast(dict[str, object], script) if isinstance(script, dict) else {}
        path, text = fields.get("path"), fields.get("text")
        if not isinstance(text, str):
            continue
        if ROBOT in text or script_runs_push(text):
            what = "contains 🤖" if ROBOT in text else "pushes, merges or closes"
            return (
                f"bridge: this command runs {path}, which {what}. The guard cannot check that inside a script: run "
                "that step as a plain command of its own, e.g. `git push origin <branch>` or `gh pr merge <number>`."
            )
    return None


_TEST_PATH_RE = re.compile(r"(?:\.py|::.*)$")
_SOURCE_RE = re.compile(r"\.(?:py|pyi|[cm]?[jt]sx?)$")
_INFO_FLAGS = frozenset({"--version", "-V", "--help", "-h"})
_MAKE_VALUE_OPTIONS = frozenset({"-C", "-f", "-I", "-o", "-W", "--directory", "--file", "--makefile"})
_PYTEST_VALUE_OPTIONS = frozenset({
    "-p", "-c", "-m", "-n", "-o", "--ignore", "--ignore-glob", "--deselect", "--rootdir", "--confcutdir", "--maxfail",
    "--durations", "--tb", "--cov", "--junitxml", "--basetemp",
})  # fmt: skip
_CARGO_VALUE_OPTIONS = frozenset({
    "-p", "--package", "-j", "--jobs", "-F", "--features", "--target", "--manifest-path", "--profile", "--exclude",
})  # fmt: skip


def find_heavy_job(command: str) -> str | None:
    """A check or build over the whole project, run on this Mac: a single test file, node id or -k filter is not one,
    nor a command handed to ssh, whose host runs it."""
    for tokens, _ in segment_command(command):
        words = _strip_runner(_drop_timeout(_drop_redirections(_drop_command_prefix(tokens))))
        if not words or _INFO_FLAGS.intersection(words):
            continue
        program, args = os.path.basename(words[0]), words[1:]
        if program == "pytest":
            positional = _list_positional(args, _PYTEST_VALUE_OPTIONS)
            if not any(_TEST_PATH_RE.search(a) for a in positional) and not any(a.startswith("-k") for a in args):
                return "pytest"
        elif program in ("pyright", "mypy", "tsc"):
            if not any(_SOURCE_RE.search(a) for a in args if not a.startswith("-")):
                return program
        elif program in ("npm", "pnpm", "yarn") and args:
            task = args[1] if args[0] == "run" and len(args) > 1 else args[0]
            passed = args[args.index("--") + 1 :] if "--" in args else []
            if task.split(":")[0] in ("test", "build") and not _list_positional(passed, frozenset()):
                return f"{program} {task}"
        elif program == "uv" and args[:1] == ["sync"]:
            return "uv sync"
        elif program == "docker" and "build" in args[:2]:
            return "docker build"
        elif program == "make":
            targets = _list_make_targets(args)
            if not targets or {"test", "build"} & set(targets):
                return " ".join(["make", *targets])
        elif program == "cargo" and args[:1] == ["test"] and not _list_positional(args[1:], _CARGO_VALUE_OPTIONS):
            return "cargo test"
        elif (
            program == "go"
            and args[:1] == ["test"]
            and not any(a.split("=")[0] == "-run" or a.endswith(".go") for a in args)
        ):
            return "go test"
    return None


def _strip_runner(words: list[str]) -> list[str]:
    while words[:2] in (["uv", "run"], ["poetry", "run"]) or words[:1] in (["npx"], ["uvx"]):
        words = words[2:] if words[0] in ("uv", "poetry") else words[1:]
        while words and words[0].startswith("-"):
            words = words[2:] if words[0] in _RUNNER_VALUE_OPTIONS else words[1:]
    if words[:2] in (["python", "-m"], ["python3", "-m"]):
        words = words[2:]
    return words


def _drop_timeout(words: list[str]) -> list[str]:
    if words[:1] != ["timeout"]:
        return words
    words = words[1:]
    while words and words[0].startswith("-"):
        words = words[2:] if words[0] in ("-s", "-k") else words[1:]
    return words[1:]


def _list_positional(args: list[str], value_options: frozenset[str]) -> list[str]:
    positional: list[str] = []
    at = 0
    while at < len(args):
        if args[at] == "--":
            break
        if args[at] in value_options:
            at += 2
            continue
        if not args[at].startswith("-"):
            positional.append(args[at])
        at += 1
    return positional


def _list_make_targets(args: list[str]) -> list[str]:
    targets: list[str] = []
    at = 0
    while at < len(args):
        arg = args[at]
        if arg in _MAKE_VALUE_OPTIONS or (arg == "-j" and at + 1 < len(args) and args[at + 1].isdigit()):
            at += 2
            continue
        if not arg.startswith("-") and "=" not in arg:
            targets.append(arg)
        at += 1
    return targets


def find_load_note(conn: sqlite3.Connection, config: Config, job: str, conversation_id: str | None) -> str | None:
    """Over the load threshold, says to run the job on worker_host, and logs it to slow.log for the leads."""
    cores = os.cpu_count() or 1
    load = os.getloadavg()[0]
    if load <= config.heavy_job_load_per_core * cores:
        return None
    remote = next((r for r in config.remotes if r.name == config.worker_host), None)
    host = remote.ssh if remote else config.worker_host
    who = _find_handle(conn, conversation_id) or (conversation_id or "?")[:8]
    log_slow("load note", f"load note: {who} {job} at load {load:.0f}")
    head = f"bridge: this Mac's load is {load:.0f} on {cores} cores, and {job} would add to it."
    if not host:
        return f"{head} Run a targeted subset (one test file, -k) or wait for the load to fall; no worker_host is set."
    return f"{head} Run it on {host} if you can, detached, then poll: {_map_host_to_detached_run(host, who)}"


def _map_host_to_detached_run(host: str, who: str) -> str:
    run = f"job-{re.sub(r'[^A-Za-z0-9_-]', '', who) or 'x'}"
    return (
        f"d={run}-$(date +%s); t=$(git stash create); "
        f'git -C "$(git rev-parse --show-toplevel)" archive ${{t:-HEAD}} | ssh {host} "mkdir ~/$d && tar -x -C '
        f'~/$d" && ssh {host} "cd ~/$d && nohup bash -lc \'<command>\' > ~/$d.log 2>&1 &", then poll '
        f'ssh {host} "tail -n 20 ~/$d.log". The whole checkout is sent with its uncommitted changes (git stash '
        "create leaves the stash list alone), not untracked files; run <command> from the same subfolder."
    )


ON_MAC = sys.platform == "darwin"
SUITE_ON_MAC_ENV = "GUILD_TESTS_ON_MAC"
"""The same override as guild-oss's tests/conftest.py, for an emergency."""
_GLOB_RE = re.compile(r"[*?[]")


def find_mac_suite_refusal(
    conn: sqlite3.Connection | None, config: Config, command: str, conversation_id: str | None, env: Mapping[str, str]
) -> str | None:
    """The owner's rule: whole and parallel test runs go to worker_host, in any repo, never to the Mac they work on."""
    if not ON_MAC or not config.worker_host or (job := find_mac_suite_job(command, env)) is None:
        return None
    remote = next((r for r in config.remotes if r.name == config.worker_host), None)
    host = remote.ssh if remote else config.worker_host
    who = (conn and _find_handle(conn, conversation_id)) or (conversation_id or "?")[:8]
    return (
        f"bridge: no {job} on this Mac: the owner's rule is that whole and parallel test runs go to the worker host, "
        f"{host}. Here, name test files or node ids (-k on a named file is fine) and run them without -n. In a "
        "checkout with scripts/host-suite.sh (guild-oss): scripts/host-suite.sh $(git rev-parse HEAD). In another "
        f"repo, run it on {host} detached, then poll: {_map_host_to_detached_run(host, who)}"
    )


_LOGIN_SUBCOMMANDS = {
    "gh": ("auth", "login"), "aws": ("sso", "login"), "gcloud": ("auth", "login"), "az": ("login",),
    "vercel": ("login",), "npm": ("login",),
}  # fmt: skip
_CLI_LOGIN = "bridge: {what} can open a login in the owner's browser, on a screen they may be sharing. Ask your lead."


def find_cli_login_refusal(command: str) -> str | None:
    """Any auth0 command, since each one starts a browser login once its session has expired, and the other CLIs'
    explicit logins."""
    for line, _ in _list_command_lines(command):
        for words, _ in line:
            program = os.path.basename(words[0]) if words else ""
            # Not -h: gh auth login reads it as --hostname.
            if "--help" in words:
                continue
            if program == "auth0":
                return _CLI_LOGIN.format(what="the auth0 CLI")
            login = _LOGIN_SUBCOMMANDS.get(program)
            if login is None:
                continue
            positional = (
                _list_aws_positionals(words[1:])
                if program == "aws"
                else [w for w in words[1:] if not w.startswith("-")]
            )
            if tuple(positional[: len(login)]) == login:
                return _CLI_LOGIN.format(what=" ".join((program, *login)))
    return None


def find_mac_suite_job(command: str, env: Mapping[str, str]) -> str | None:
    """A parallel pytest, one whose selectors are not all test files or node ids (none, a directory, a glob), or make
    test; GUILD_TESTS_ON_MAC=1 in the session's environment lets it run."""
    if env.get(SUITE_ON_MAC_ENV) == "1":
        return None
    prefixes: list[list[str]] = []
    segments = segment_command(command, prefixes=prefixes, redirections=[])
    for (tokens, _), prefix in zip(segments, prefixes, strict=True):
        words, assigned = _unwrap_launchers(tokens, prefix)
        seen = {**env, **assigned}
        if not words or _INFO_FLAGS.intersection(words):
            continue
        program, args = os.path.basename(words[0]), words[1:]
        if program in _SHELLS:
            # The shell's script inherits what its command assigned, except the owner's override.
            inner_env = {**seen, SUITE_ON_MAC_ENV: env.get(SUITE_ON_MAC_ENV, "")}
            if job := next(
                filter(None, (find_mac_suite_job(c, inner_env) for c in _list_inner_commands(program, words))), None
            ):
                return job
        elif program == "pytest" and not {"--collect-only", "--co"} & set(args):
            try:
                addopts = shlex.split(seen.get("PYTEST_ADDOPTS", ""))
            except ValueError:
                addopts = []
            parallel, selectors = _read_pytest_args([*addopts, *args])
            if parallel:
                return "parallel pytest"
            if not selectors or not all(
                _TEST_PATH_RE.search(s) and not _GLOB_RE.search(s.split("::")[0]) for s in selectors
            ):
                return "whole-suite pytest"
        elif program == "make" and "test" in _list_make_targets(args):
            return "make test"
    return None


_PYTHON_RE = re.compile(r"python[\d.]*")
_PYTHON_VALUE_OPTIONS = frozenset({"-X", "-W", "--check-hash-based-pycs"})


def _strip_python_module(words: list[str]) -> list[str]:
    at = 1
    while at < len(words) and words[at].startswith("-") and words[at] != "-m":
        at += 2 if words[at] in _PYTHON_VALUE_OPTIONS else 1
    return words[at + 1 :] if words[at : at + 1] == ["-m"] else words


_ASSIGNMENT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)


def _unwrap_launchers(words: list[str], prefix: list[str]) -> tuple[list[str], dict[str, str]]:
    """The program under any order of wrappers, uv run and python -m, with the variables assigned on the way."""
    dropped = list(prefix)
    while True:
        before = len(words)
        stripped = strip_prefixes(_drop_command_prefix(words))
        dropped += words[: len(words) - len(stripped)]
        words = _strip_runner(stripped)
        if words and _PYTHON_RE.fullmatch(os.path.basename(words[0])):
            words = _strip_python_module(words)
        if len(words) == before:
            return words, {m[1]: m[2] for w in dropped if (m := _ASSIGNMENT_RE.fullmatch(w))}


_SUITE_PYTEST_VALUE_OPTIONS = _PYTEST_VALUE_OPTIONS | {
    "-k", "-r", "-W", "--pythonwarnings", "--override-ini", "--durations-min", "--cov-report", "--cov-config",
    "--junit-xml", "--log-file", "--log-level", "--log-format", "--log-date-format", "--log-file-level",
    "--log-file-format", "--log-file-date-format", "--log-cli-level", "--log-cli-format", "--log-cli-date-format",
    "--import-mode", "--capture", "--color", "--config-file", "--dist", "--maxprocesses", "--tx", "--timeout",
    "--reruns", "--report-log", "--html", "--lfnf", "--last-failed-no-failures", "--doctest-glob",
}  # fmt: skip


def _read_pytest_args(args: list[str]) -> tuple[bool, list[str]]:
    """Whether -n asks for workers, and the selectors: words that are no option or option value, all after --."""
    parallel = False
    selectors: list[str] = []
    at = 0
    while at < len(args):
        arg = args[at]
        if arg == "--":
            selectors += args[at + 1 :]
            break
        if arg in ("-n", "--numprocesses"):
            parallel |= at + 1 < len(args) and args[at + 1] != "0"
            at += 1
        elif arg.startswith("--numprocesses="):
            parallel |= arg.split("=", 1)[1] != "0"
        elif arg.startswith("-n") and not arg.startswith("--"):
            parallel |= arg[2:].removeprefix("=") != "0"
        elif arg in _SUITE_PYTEST_VALUE_OPTIONS:
            at += 1
        elif not arg.startswith("-"):
            selectors.append(arg)
        at += 1
    return parallel, selectors


def _find_handle(conn: sqlite3.Connection, conversation_id: str | None) -> str | None:
    if not conversation_id:
        return None
    row = conn.execute(
        "SELECT s.handle FROM instances i JOIN surfaces s ON s.surface = i.surface "
        "WHERE i.conversation_id = ? AND s.handle IS NOT NULL ORDER BY i.last_observed_at DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    return str(row[0]) if row else None


ARTIFACT_REFUSAL = (
    "Pages are local: write _pages/<slug>/index.html, `bridge page add <slug>`, and link "
    "{pages_base_url}<slug>. The team never publishes to claude.ai."
)


HOST_ARTIFACT_REFUSAL = (
    "The team never publishes to claude.ai: its pages are local, on the Mac. Push the page's HTML or tell your lead "
    "its path, and the lead adds it with `bridge page add`."
)


SKILL_TOOL = "Skill"
SEND_MESSAGE_TOOL = "SendMessage"
PEER_WAKE_REFUSAL = (
    "bridge: agents don't wake each other (owner's rule); use bridge send, it arrives with the next batch."
)


def find_lead_skill_refusal(conn: sqlite3.Connection, config: Config, payload: dict[str, object]) -> str | None:
    """A lead or the assistant routes and reviews, and a skill's body would ride in its long-lived context; a locked
    tab or the owner typing there changes nothing. A plugin or directory skill (a:b) matches by its last part."""
    tool_input = payload.get("tool_input")
    skill = cast(dict[str, object], tool_input).get("skill") if isinstance(tool_input, dict) else None
    if not isinstance(skill, str) or skill.rsplit(":", 1)[-1] in config.lead_skills:
        return None
    row = conn.execute(
        "SELECT s.surface, s.handle FROM instances i JOIN surfaces s ON s.surface = i.surface "
        "WHERE i.conversation_id = ? AND i.ended_at IS NULL ORDER BY i.first_seen_at DESC LIMIT 1",
        (str(payload.get("session_id") or ""),),
    ).fetchone()
    if row is None or (row["handle"] != config.assistant_handle and find_lead_on_surface(conn, row["surface"]) is None):
        return None
    give_to = "a lead (bridge send <lead>)" if row["handle"] == config.assistant_handle else "a worker (guild worker)"
    return (
        f"Leads and the assistant route and review: give this to {give_to}. "
        f"Allowed here: {', '.join(config.lead_skills)}."
    )


def is_message_to_another_session(conn: sqlite3.Connection, payload: dict[str, object]) -> bool:
    """SendMessage's `to` is a name; only the name a live session registered is told apart from a subagent's, so any
    other form (a subagent's name, a socket address) passes."""
    tool_input = payload.get("tool_input")
    to = cast(dict[str, object], tool_input).get("to") if isinstance(tool_input, dict) else None
    if not isinstance(to, str) or not to:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM instances WHERE peer_name = ? AND ended_at IS NULL AND conversation_id != ? LIMIT 1",
            (to, str(payload.get("session_id") or "")),
        ).fetchone()
        is not None
    )


def check_host_artifact(conn: sqlite3.Connection, config: Config, surface: str) -> str:
    """Every host worker has a lead, so only a locked tab makes it personal."""
    return "" if is_surface_locked(conn, config, surface) else _deny(HOST_ARTIFACT_REFUSAL)


def is_team_conversation(conn: sqlite3.Connection, config: Config, conversation_id: str, pane: str | None) -> bool:
    """A lead, the assistant, or a session in or under the tab of either, outside a locked tab: the owner's other
    sessions are not. pane, the hook's own, stands in for a nested claude, whose instance has no surface."""
    row = conn.execute(
        "SELECT surface FROM instances WHERE conversation_id = ? AND ended_at IS NULL ORDER BY first_seen_at DESC",
        (conversation_id,),
    ).fetchone()
    surface = (row["surface"] if row else None) or pane
    if surface is None or is_surface_locked(conn, config, surface):
        return False
    own = conn.execute("SELECT handle FROM surfaces WHERE surface = ?", (surface,)).fetchone()
    if (own is not None and own["handle"] == config.assistant_handle) or find_lead_of(conn, surface)[1] is not None:
        return True
    return any(
        conn.execute(
            "SELECT 1 FROM surfaces WHERE agterm_session = ? AND handle = ?", (tab, config.assistant_handle)
        ).fetchone()
        for tab in list_tab_lineage(conn, surface)
    )


def _spends_gh_quota(command: str) -> bool:
    return any(
        is_quota_spending([os.path.basename(words[0]), *words[1:]] if words else [])
        for line, _ in _list_command_lines(command)
        for words, _ in line
    )


def _is_worker(
    conn: sqlite3.Connection,
    config: Config,
    conversation_id: str,
    host_checkout: HostRepoReader | None,
    env: Mapping[str, str] | None,
) -> bool:
    """A host worker, or a tab under a lead or under the assistant that is neither of theirs nor locked: leads, the
    assistant itself (wherever it is nested) and the owner's own sessions are not."""
    row = conn.execute(
        "SELECT surface FROM instances WHERE conversation_id = ? AND ended_at IS NULL ORDER BY first_seen_at DESC",
        (conversation_id,),
    ).fetchone()
    surface = (row["surface"] if row else None) or (env or {}).get("AGTERM_PANE_ID")
    if surface is None:
        return host_checkout is not None
    if is_surface_locked(conn, config, surface):
        return False
    own = conn.execute("SELECT handle FROM surfaces WHERE surface = ?", (surface,)).fetchone()
    if own is not None and own["handle"] == config.assistant_handle:
        return False
    if host_checkout is not None:
        return True
    lead_surface = find_lead_of(conn, surface)[1]
    if lead_surface is not None:
        return lead_surface != surface
    return any(
        conn.execute(
            "SELECT 1 FROM surfaces WHERE agterm_session = ? AND handle = ?", (tab, config.assistant_handle)
        ).fetchone()
        for tab in list_tab_lineage(conn, surface)[1:]
    )


def _find_approval_of_another(conn: sqlite3.Connection, config: Config, command: str) -> str | None:
    if (found := find_waiver_asker(conn, command, now_ms())) is None:
        return None
    asker, expires_at = found
    return _APPROVED_FOR_ANOTHER.format(
        owner_at_start=config.owner_name_at_start,
        asker=_find_handle(conn, asker) or f"conversation {asker[:8]}",
        until=map_ms_to_local_time(expires_at, "%H:%M:%S"),
    )


def find_text_denial(
    conn: sqlite3.Connection | None,
    payload: dict[str, object],
    config: Config,
    host_checkout: HostRepoReader | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """The refusals that need no bridge DB (conn only names the caller), so they hold when it cannot be read."""
    from bridge.title_guard import (
        CREATE_RULE,
        PR_BODY_RULE,
        PROJECT_RULE,
        STATUS_AND_BASIS_RULE,
        find_leak_refusal,
        find_owner_label_writes,
        find_prefixed_linear_title,
        find_prefixed_pr_body,
        find_prefixed_titles,
        find_projectless_linear_create,
        find_unbased_linear_create,
        find_unsourced_owner_refusal,
        find_unstated_linear_create,
        map_label_write_to_denial,
        map_titles_to_denial,
    )

    raw_input = payload.get("tool_input")
    tool_input = cast(dict[str, object], raw_input) if isinstance(raw_input, dict) else {}
    tool = str(payload.get("tool_name") or "")
    if (linear_title := find_prefixed_linear_title(tool, tool_input)) is not None:
        return _deny(map_titles_to_denial([linear_title]))
    if config.linear_require_status_and_basis and (
        find_unstated_linear_create(tool, tool_input) or find_unbased_linear_create(tool, tool_input)
    ):
        return _deny(STATUS_AND_BASIS_RULE)
    if config.autonomy_for("new_issue") == "ask" and find_unbased_linear_create(tool, tool_input):
        return _deny(CREATE_RULE)
    if config.linear_require_project and find_projectless_linear_create(tool, tool_input):
        return _deny(PROJECT_RULE)
    cwd = _str(payload, "cwd") or os.getcwd()
    home = (host_checkout.home or "~") if host_checkout else None
    if secret_read := find_secret_read_refusal(config.secret_dirs, tool, tool_input, cwd, home):
        return _deny(secret_read)
    if unsourced := find_unsourced_owner_refusal(config, tool, tool_input, cwd, read_files=host_checkout is None):
        return _deny(unsourced)
    command = tool_input.get("command")
    if tool != "Bash" or not isinstance(command, str):
        return ""
    local = host_checkout is None
    refusal = (
        find_kill_by_name_refusal(command)
        or find_untargeted_agterm_refusal(command)
        or find_codex_stdin_refusal(command)
        or (CARD_ANSWER_REFUSAL if is_card_answer(command) else None)
        or find_rule_refusal(command, config)
        or find_rerun_failed_refusal(
            command, cwd, config.rerun_failed_refusals, host_checkout or read_repo_facts, env or {}, home
        )
        or find_kept_sandbox_refusal(config, command)
        or find_unnamed_cluster_refusal(command)
        or (find_codex_read_refusal(command, _str(payload, "cwd") or os.getcwd()) if local else None)
        or (find_mac_suite_refusal(conn, config, command, _str(payload, "session_id"), env or {}) if local else None)
        or (map_titles_to_denial(titles) if (titles := find_prefixed_titles(command)) else None)
        or (PR_BODY_RULE if find_prefixed_pr_body(command, cwd, read_files=local) else None)
        or (find_leak_refusal(conn, command, cwd) if local else None)
        or (
            map_label_write_to_denial(config.review_owner_label, config.owner_name, writes[0])
            if (writes := find_owner_label_writes(command, config.review_owner_label))
            else None
        )
    )
    return _deny(refusal) if refusal else ""


def _check_pre_tool_use(
    conn: sqlite3.Connection,
    payload: dict[str, object],
    config: Config,
    host_checkout: HostRepoReader | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Denies a robot-prefixed title, a change to the owner's label, a PR that would name no issue or change another
    team's restricted path without a why and the assistant's OK, an answer to a colleague's comment no call handles
    yet, a shell command a prod or secrets rule refuses, or one that would mutate a resource another live session has
    claimed.

    host_checkout is set for a host worker: git facts come from its report, and a merge it names no PR for is refused.
    """
    # From the start: the checks before the merge's may read GitHub too, and a hook past its limit lets it through.
    merge_deadline = time.monotonic() + MERGE_CHECK_BUDGET_S
    if is_artifact_publish(payload) and is_team_conversation(
        conn, config, str(payload.get("session_id") or ""), (env or {}).get("AGTERM_PANE_ID")
    ):
        return _deny(ARTIFACT_REFUSAL.format(pages_base_url=f"http://127.0.0.1:{config.dashboard_port}/p/"))
    if payload.get("tool_name") == SKILL_TOOL:
        refusal = find_lead_skill_refusal(conn, config, payload)
        return _deny(refusal) if refusal else ""
    if payload.get("tool_name") == SEND_MESSAGE_TOOL:
        return _deny(PEER_WAKE_REFUSAL) if is_message_to_another_session(conn, payload) else ""
    from bridge.title_guard import (  # it loads the review modules, which other hooks never use
        find_colleague_reply_refusal,
        find_early_backport_refusal,
        find_missing_issue_refusal,
        find_restricted_path_refusal,
    )

    raw_input = payload.get("tool_input")
    tool_input = cast(dict[str, object], raw_input) if isinstance(raw_input, dict) else {}
    command = tool_input.get("command")
    if payload.get("tool_name") == "Bash" and isinstance(command, str) and (rule := find_rule_refusal(command, config)):
        unprotected = replace(config, prod_kube_contexts=())
        session = _str(payload, "session_id") or ""
        if other_rule := find_rule_refusal(command, unprotected):
            # An approval lifts only the production rule: say which other one still holds.
            return _deny(other_rule)
        if config.autonomy_for("prod_writes") == "never":
            return _deny(rule)
        if not find_command_waiver(conn, command, session, now_ms()):
            return _deny(_find_approval_of_another(conn, config, command) or rule)
        # Waived: every other check still runs, and the waiver is spent only if none refuses.
        decision = _check_pre_tool_use(conn, payload, unprotected, host_checkout, env)
        if _is_denial(decision) or not take_command_waiver(conn, command, session, now_ms()):
            return decision if _is_denial(decision) else _deny(rule)
        return decision
    if denial := find_text_denial(conn, payload, config, host_checkout, env):
        return denial
    if payload.get("tool_name") != "Bash" or not isinstance(command, str):
        return ""
    if (
        config.gh_quota_reserve
        and _spends_gh_quota(command)
        and _is_worker(conn, config, str(payload.get("session_id") or ""), host_checkout, env)
        and (low_quota := find_quota_refusal(config.gh_quota_reserve))
    ):
        return _deny(low_quota)
    # Only on this Mac: a host worker's login cannot open a browser on the owner's screen.
    if (
        host_checkout is None
        and (login := find_cli_login_refusal(command))
        and _is_worker(conn, config, str(payload.get("session_id") or ""), None, env)
    ):
        return _deny(login)
    cwd = _str(payload, "cwd")
    if host_checkout is None:
        missing_issue = find_missing_issue_refusal(conn, config, command, cwd or os.getcwd())
    else:
        missing_issue = find_missing_issue_refusal(conn, config, command, cwd, host_checkout, read_files=False)
    if missing_issue:
        return _deny(missing_issue)
    if host_checkout is None:
        early_backport = find_early_backport_refusal(conn, config, command, cwd or os.getcwd())
    else:
        early_backport = find_early_backport_refusal(conn, config, command, cwd, host_checkout, read_files=False)
    if early_backport:
        return _deny(early_backport)
    session = _str(payload, "session_id")
    if host_checkout is None:
        restricted = find_restricted_path_refusal(conn, config, command, cwd or os.getcwd(), session)
    else:
        restricted = find_restricted_path_refusal(conn, config, command, cwd, session, host_checkout, read_files=False)
    if restricted:
        return _deny(restricted)
    where = cwd if host_checkout is not None else cwd or os.getcwd()
    if reply := find_colleague_reply_refusal(conn, config, command, where, host_checkout):
        return _deny(reply)
    unreadable: list[Unreadable] = []
    if host_checkout is None:
        targets = map_command_to_targets(command, _str(payload, "cwd") or os.getcwd(), unreadable)
    else:
        targets = map_command_to_targets(
            command, _str(payload, "cwd") or "", unreadable, host_checkout, strict=True,
            home=host_checkout.home,
        )  # fmt: skip
    if any(t.pushed is not None for t in targets):
        from bridge.empty_files import find_host_new_empty_files, find_new_empty_files, map_empty_files_to_denial

        if empty := (
            find_new_empty_files(targets)
            if host_checkout is None
            else find_host_new_empty_files(targets, host_checkout.checkouts)
        ):
            return _deny(map_empty_files_to_denial(empty))
        if config.actionlint_on_push:
            from bridge.workflow_lint import (
                find_host_workflow_lint_errors,
                find_workflow_lint_errors,
                map_workflow_lint_errors_to_denial,
            )

            if lint_errors := (
                find_workflow_lint_errors(targets)
                if host_checkout is None
                else find_host_workflow_lint_errors(targets, host_checkout.checkouts)
            ):
                return _deny(map_workflow_lint_errors_to_denial(lint_errors))
    targets, unread_stack = map_stack_targets_to_pr_targets(targets, merge_deadline)
    if unread_stack:
        return _deny(unread_stack)
    all_targets = add_merge_base_targets(conn, targets)
    conflicts = find_conflicts(conn, all_targets, _str(payload, "session_id"))
    held = find_held_writes(conn, all_targets)
    waived: list[str] = []
    now = time.time_ns() // 1_000_000
    blocks = find_merge_blocks(conn, config, targets, now, waived, merge_deadline)
    # The Mac sees a host only through the facts of the checkouts its gbridge reported: a push or merge it cannot
    # read could be to any branch or PR. On the Mac only a merge or close whose text hides its PR is refused, and a
    # push or merge written so the guard cannot read it (bash -c or -s, eval, xargs, sudo, find -exec, a url, -c).
    unnamed = unreadable if host_checkout is not None else [u for u in unreadable if u.refused_on_mac]
    if not conflicts and not blocks and not unnamed and not held:
        conversation_id = _str(payload, "session_id")
        pushed = [
            (parts[1], parts[2])
            for t in targets
            if t.action == "git push" and len(parts := t.key.split(":", 2)) == 3 and parts[0] == "branch"
        ]
        if host_checkout is not None and conversation_id and pushed:
            from bridge.review_classify import record_host_pushes  # a third of every hook's start-up otherwise

            with transaction(conn):
                record_host_pushes(conn, config, conversation_id, pushed, time.time_ns() // 1_000_000)
        return _note("\n".join(waived)) if waived else ""
    lines = map_held_writes_to_lines(held, config.owner_name, now)
    lines += map_merge_blocks_to_lines(blocks, config.owner_name, config.owner_name_at_start)
    readable = host_checkout.roots if host_checkout is not None else None
    lines += [map_unreadable_to_line(u, readable) for u in unnamed[:1]]
    if not conflicts:
        return _deny("\n".join(lines))
    lines += [
        f"bridge: {h.resource} is reserved by session {h.holder_handle}"
        + (f" ({h.reason})" if h.reason else "")
        + "; this command would change it."
        for h in conflicts
    ]
    holder = conflicts[0]
    lines.append(
        f'Ask the holder first: bridge send {holder.holder_handle} "need {holder.resource} for …, can you release it?" '
        "--request — then retry once they release. If the user explicitly told you to go ahead anyway, tell the "
        "user it is blocked by this reservation; only the user may take it over."
    )
    return _deny("\n".join(lines))


def map_unreadable_to_line(unreadable: Unreadable, readable: tuple[str, ...] | None) -> str:
    """readable: on a worker host, the directories whose checkouts the guard reads; None on the Mac."""
    text = unreadable.text[:120]
    where = ""
    if readable is not None:
        places = " or ".join(readable) if readable else "no directory (bridge does not know this worker's)"
        where = (
            f" On a worker host bridge reads the plain git settings only of a checkout under {places}: run it "
            "there, as `cd <checkout> && <command>` or from that directory."
        )
    if unreadable.kind == WRAPPED:
        return (
            f"bridge: the guard cannot read this push or merge ({text}); write it as a plain `git push <remote> "
            "<branch>` or `gh pr merge <number>`, not inside bash -c or -s, a heredoc or pipe into a shell, eval, "
            "xargs, sudo, find -exec or env -S, to a remote name rather than a url and with no -c setting but user.*, "
            "color.* or advice.*, so the guard can read it."
        )
    if unreadable.kind == MERGE:
        return (
            f"bridge: this merge names no PR the guard can identify ({text}).{where} Name the PR plainly, with no "
            "variable or repo-picking environment: `gh pr merge <number> -R <owner>/<repo>` or its URL."
        )
    if unreadable.kind == STACK_MERGE:
        return (
            f"bridge: this stack merge names no stack the guard can identify ({text}).{where} Give the number of the "
            "stack, or of its last PR to merge, with no variable, from a checkout of its repository (it takes no -R): "
            "`cd <checkout> && gh stack merge <number> --squash --yes`."
        )
    if unreadable.kind == CLOSE:
        return (
            f"bridge: this close names no PR the guard can identify ({text}).{where} Name the PR plainly, with no "
            "variable or repo-picking environment: `gh pr close <number> -R <owner>/<repo>` or its URL."
        )
    if unreadable.kind == PUSH:
        return (
            f"bridge: this push names no branch the guard can read ({text}).{where} Name it plainly: "
            "`git push origin <branch>`."
        )
    return (
        f"bridge: this command mentions a push, merge or close the guard cannot read ({text}). On a worker host "
        "bridge passes only a push, merge or close it reads: run it as a plain command of its own, not inside "
        "if/then, a subshell, bash -c, eval, xargs, a pipe into another program or a substitution, and with no "
        "repo-picking environment such as GH_REPO or GIT_DIR. E.g. `git push origin <branch>` or "
        "`gh pr merge <number> -R <owner>/<repo>`." + (_BODY_FILE_HINT if _is_text_with_code(unreadable.text) else "")
    )


# A backtick or $( in a comment's text reads as a command the shell may run; from a file it is only text.
_BODY_FILE_HINT = (
    " A comment or reply whose text shows code (backticks, $(…)): write the text to a file and pass it as "
    "`gh pr comment <number> --body-file <file>` or `gh api <path> -F body=@<file>`."
)


def _is_text_with_code(text: str) -> bool:
    return re.search(r"(?:^|\s)gh\s", text) is not None and ("`" in text or "$(" in text)


def _note(context: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": context}})


def _is_denial(decision: str) -> bool:
    return bool(decision) and json.loads(decision)["hookSpecificOutput"].get("permissionDecision") == "deny"


def _deny(reason: str) -> str:
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )


def _find_window_share(conn: sqlite3.Connection, surface: str | None) -> float:
    """A tab with a lead above it, not a lead itself, is a worker."""
    lead_surface = find_lead_of(conn, surface)[1]
    return WORKER_WINDOW_SHARE if lead_surface is not None and lead_surface != surface else COMPACT_AT_WINDOW_SHARE


def handle_hook(
    conn: sqlite3.Connection,
    event: str,
    payload: dict[str, object],
    env: Mapping[str, str],
    config: Config,
    event_ns: int,
    measure: bool = False,
    caller: HookCaller | None = None,
) -> HookResult:
    conversation_id = _str(payload, "session_id")
    cwd = _str(payload, "cwd")
    at_ms = event_ns // 1_000_000
    if caller is None:
        if is_nested_codex_hook(_str(payload, "transcript_path"), env):
            # Its start, mail and end belong to no tab; the guard still runs, from PreToolUse.
            return HookResult(None, "", "nested-codex")
        pid_text = env.get("CLAUDE_PID", "")
        if not pid_text.isdigit():
            return HookResult(None, "", "no-pid")
        pid = int(pid_text)
        found_start = process_start_ms(pid)
        if found_start is None:
            return HookResult(None, "", "no-process")
        proc_start = found_start
        # Everything that touches the filesystem happens before the write lock is taken.
        session_file = read_session_file(pid)
        proc = process_args(pid)
        nested = proc is not None and is_nested_agent(pid, proc.env, proc.argv)
        git = read_git_info(cwd) if cwd else None
        surface_seen = None if nested else map_env_to_surface(env)
        transcript_path = _str(payload, "transcript_path")
    else:
        # Its files are on the host: no session file, git from the host, no transcript to read here.
        pid, proc_start, session_file, nested = caller.pid, caller.proc_start_ms, None, False
        git, surface_seen, transcript_path = caller.git, caller.surface, None
    safety_stop_at: object = None
    if event == "Notification":
        if caller is not None:
            safety_stop_at = payload.get("safety_stop_at")
        elif transcript_path:
            safety_stop_at = find_safety_stop_at(transcript_path)
    pr_repo = config.pr_repo_for(git.repo if git else None)
    # A subagent's hooks carry the parent's session and transcript, but its tool results never reach the main
    # context and nothing injected there reaches the main conversation: no context reading, mail or roles.
    in_subagent = bool(_str(payload, "agent_id"))
    reads_context = bool(config.compact_at_tokens) and event in _CONTEXT_EVENTS
    # A cut turn's tail tells whether the model answered since bridge last resumed it.
    tail = (
        read_transcript_tail(Path(transcript_path))
        if transcript_path and not in_subagent and (reads_context or event == "StopFailure")
        else None
    )
    text = _str(payload, "prompt") if event == "UserPromptSubmit" else _str(payload, "last_assistant_message")
    refs = extract_refs(text, issue_prefixes=config.issue_prefixes, default_repo=pr_repo) if text else []
    observation = Observation(
        pid=pid,
        proc_start_ms=proc_start,
        conversation_id=conversation_id,
        cwd=cwd,
        surface=surface_seen,
        kind=caller.kind if caller else session_file.kind if session_file else None,
        peer_name=session_file.name if session_file else None,
        version=session_file.version if session_file else None,
        peer_messaging=session_file.peer_messaging if session_file else None,
        transcript_path=None if is_codex_subagent_rollout(transcript_path, conversation_id) else transcript_path,
        git=git,
        may_switch_conversation=event in ("SessionStart", "UserPromptSubmit"),
        agent=map_transcript_to_agent(transcript_path),
    )
    # A start whose own hook failed is made up by the conversation's next hook that can reach it.
    may_make_up = bool(
        conversation_id
        and event in _DELIVERY_EVENTS
        and event != "SessionStart"
        and not in_subagent
        and has_pending_start(conversation_id)
    )
    taken: TakenStart | None = None
    pending: PendingStart | None = None
    starting = event == "SessionStart"
    start_recorded = False
    contexts: list[str] = []
    stop_reason: str | None = None
    restored: Part | None = None
    worker_compacted = False
    reopened = 0
    packed: Packed | None = None
    sent_mail: list[tuple[int, Recipient]] = []
    counts_tool_calls = False
    surface = observation.surface.surface if observation.surface else None
    drive: str | None = None
    can_drive = not nested and caller is None and map_env_to_can_drive(env)
    pin_conversation: str | None = None
    hint_due: int | None = None
    # Under heavy load a holder's few milliseconds stretch past the first wait; one longer try keeps this turn's mail.
    with (
        _settle_taken_start(conversation_id, lambda: taken),
        transaction(conn, retry_busy_timeout_ms=HOOK_RETRY_BUSY_TIMEOUT_MS),
    ):
        prompt_id = _str(payload, "prompt_id")
        replayed = bool(conversation_id and prompt_id and is_seen_prompt(conn, conversation_id, prompt_id))
        if event == "UserPromptSubmit" and (replayed or is_harness_prompt(text or "")):
            # Replayed or harness prompts must not move the tab back to the conversation they came from.
            observation = replace(observation, may_switch_conversation=False)
        observed = observe_instance(conn, observation, at_ms, event_ns)
        instance_id = observed.instance_id
        if may_make_up and conversation_id and observed.current:
            # Taken under the write lock, so of two hooks racing for it only one makes the start up.
            taken = take_pending_start(conversation_id)
            if taken is not None:
                pending = taken.pending
                starting = True
                restored = record_made_up_start(conn, conversation_id, pending, observed, surface)
        if event == "SessionStart":
            start_recorded = observed.current
            forget_lead_role(conn, surface)
            forget_assistant_role(conn, surface)
            source = _str(payload, "source") or "startup"
            if conversation_id:
                set_start_source(conn, conversation_id, source)
            # Compaction happens mid-turn; it must not flip a working session to idle.
            if source != "compact" and observed.current:
                conn.execute("UPDATE instances SET ended_at = NULL WHERE instance_id = ?", (instance_id,))
                record_activity(conn, instance_id, "idle", event_ns)
            previous = observed.previous_conversation_id
            if source == "clear" and observed.current and conversation_id and previous and previous != conversation_id:
                reopen_before_clear(conn, previous)
                retarget_open_messages(conn, previous, conversation_id, instance_id)
            if source == "compact" and conversation_id and observed.current:
                reopened = reset_after_compaction(conn, conversation_id, at_ms)
                # Only a compaction bridge started is followed by its "continue"; any other one ends the cycle.
                if take_phase(conn, conversation_id, PHASE_COMPACTING, PHASE_CONTINUE):
                    drive = "continue"
                take_phase(conn, conversation_id, PHASE_REQUESTED, None)
                kept = load_keep(conn, conversation_id)
                if kept:
                    restored = convert_keep_to_part(kept[0], kept[1], at_ms)
                worker_compacted = not is_surface_locked(conn, config, surface) and is_nested_tab(conn, surface)
            pinnable = not nested and caller is None and env.get("AGTERM_SESSION_ID")
            if pinnable and source in _PIN_SOURCES:
                pin_conversation = conversation_id
        elif event == "UserPromptSubmit" and conversation_id and is_harness_prompt(text or ""):
            # Task notifications and similar harness messages arrive as prompts but are not the user's words, except a
            # dashboard message bridge typed in.
            if is_typed_user_message(conn, conversation_id, text or ""):
                record_owner_message(conn, conversation_id, at_ms)
            else:
                record_mail_turn(conn, conversation_id, at_ms)
            if observed.current:
                record_activity(conn, instance_id, "active", event_ns)
            if (text or "").lstrip().startswith(TASK_NOTIFICATION):
                # Mail or a finished task started a turn after compaction: it goes on without a typed "continue".
                take_phase(conn, conversation_id, PHASE_CONTINUE, None)
        elif event == "UserPromptSubmit" and conversation_id:
            fresh = record_prompt(conn, conversation_id, text or "", prompt_id, at_ms)
            # The user picked the conversation up again; a typed "continue" would now land on top of their work.
            take_phase(conn, conversation_id, PHASE_CONTINUE, None)
            if fresh and observed.current:
                record_activity(conn, instance_id, "active", event_ns)
            if fresh:
                record_owner_message(conn, conversation_id, at_ms)
                add_refs(conn, conversation_id, refs, "prompt", at_ms)
                add_branch_refs(conn, conversation_id, git.branch if git else None, config, at_ms)
        elif event == "Stop":
            if observed.current:
                record_activity(conn, instance_id, "idle", event_ns)
            if (
                conversation_id
                and observed.current
                # A request bridge sent as a message may still wait for this very turn to end to be typed.
                and is_request_delivered(conn, conversation_id)
                and take_phase(conn, conversation_id, PHASE_REQUESTED, PHASE_COMPACTING)
            ):
                drive = "compact"
                # The drive starts now, however long ago the request went out: serve's watcher dates its end by this.
                conn.execute(
                    "UPDATE conversations SET compact_requested_at = ? WHERE conversation_id = ?",
                    (at_ms, conversation_id),
                )
            if conversation_id and text:
                record_reply(conn, conversation_id, text, at_ms)
                add_refs(conn, conversation_id, refs, "reply", at_ms)
            if conversation_id and observed.current and not in_subagent:
                reminder, stops_turn = take_answers_reminder(
                    conn, config, conversation_id, surface, text or "", payload.get("stop_hook_active") is True
                )
                if stops_turn:
                    stop_reason = reminder
                elif reminder:
                    save_later_parts(conn, conversation_id, [*take_later_parts(conn, conversation_id), Part(reminder)])
        elif event == "StopFailure" and conversation_id and observed.current and not in_subagent:
            # No Stop follows: without this the tab stays "active", so no probe may tell its grey suggestion apart.
            record_activity(conn, instance_id, "idle", event_ns)
            # A request to save notes and end the turn died with it; the next prompt asks again.
            if read_phase(conn, conversation_id) == PHASE_REQUESTED:
                give_up_driving(conn, conversation_id)
            if not nested:
                answered_at = tail.reading.at_ms if tail and tail.reading else None
                error = _str(payload, "error")
                sent_mail = take_turn_cut(conn, config, conversation_id, surface, error, text, answered_at, at_ms)
                if caller is not None:
                    # On the host the worker types gbridge.
                    for message_id, _ in sent_mail:
                        conn.execute(
                            "UPDATE messages SET body = replace(body, 'bridge inbox', 'gbridge inbox') WHERE id = ?",
                            (message_id,),
                        )
        elif event == CODEX_INTERRUPT and observed.current:
            record_activity(conn, instance_id, "idle", event_ns)
        elif event == "Notification":
            if observed.current:
                set_attention(conn, instance_id, "permission", event_ns)
                if conversation_id and isinstance(safety_stop_at, int):
                    sent_mail = take_safety_stop(conn, config, conversation_id, surface, safety_stop_at, at_ms)
            # The next tool call must reach Python so the attention flag clears promptly.
            hint_due = 0
        elif event == "SessionEnd" and observed.current and _str(payload, "reason") not in _NON_TERMINAL_END_REASONS:
            mark_ended(conn, instance_id, at_ms, event_ns)
        # A cut turn's failure counts at once: a context over its window is then compaction's to cure, not a resume's.
        failure_counts = reads_context or (event == "StopFailure" and bool(config.compact_at_tokens))
        if failure_counts and tail is not None and conversation_id and observed.current:
            record_failed_turns(conn, conversation_id, tail)
        if reads_context and tail is not None and tail.reading is not None and conversation_id and observed.current:
            warning = record_context(
                conn,
                conversation_id,
                tail.reading,
                # The usage predates this prompt or tool result; a large one can jump straight to compaction.
                estimate_pending_tokens(event, payload),
                config.compact_at_tokens,
                _find_window_share(conn, surface),
                can_deliver=event in _DELIVERY_EVENTS,
                driven=can_drive,
                at_ms=at_ms,
            )
            if warning:
                contexts.append(warning)
        if event in _DELIVERY_EVENTS and not in_subagent:
            leftover = False
            # A locked tab is left out: its mail waits, unacknowledged, and it gets no reminders. So does a tab whose
            # context is full: the request carrying it would fail, and it comes after compaction instead.
            owner = bool(
                conversation_id
                and observed.current
                and is_delivery_owner(conn, conversation_id, instance_id)
                and not is_conversation_locked(conn, config, conversation_id)
                and not is_context_full(conn, conversation_id)
            )
            # What waited from the last message goes first; a new start rebuilds roles and notes, so those copies go.
            parts = take_later_parts(conn, conversation_id) if owner and conversation_id else []
            if starting:
                parts = [p for p in parts if not p.rebuilt]
            if pending is not None:
                parts = [*pending.later, *parts]
            parts, waiting_user = split_user_parts(parts)
            typed: tuple[tuple[int, tuple[Part, ...]], ...] = ()
            # A full context would fail the request carrying them; the typed line names bridge show for that case.
            if event == "UserPromptSubmit" and conversation_id and not is_context_full(conn, conversation_id):
                typed = find_cut_user_parts(conn, conversation_id, text or "")
                # Typed prompts are harness prompts, which record no prompt_id unless marked here.
                if typed and prompt_id is not None and not mark_prompt_seen(conn, conversation_id, prompt_id, at_ms):
                    typed = ()
            if restored:
                # First of all, even what waited: alone it always fits, so the list is never left waiting.
                parts.insert(0, restored)
            # The start's fallback already gave the role and notes; taking them here only records that.
            give_roles = not (pending is not None and pending.shown)
            if owner and conversation_id:
                limit = config.lead_tool_calls_without_worker
                counted = add_tool_calls_since_worker(conn, surface, int(event in _TOOL_CALL_EVENTS), limit)
                if counted:
                    name, calls = counted
                    counts_tool_calls = calls < limit
                    if not counts_tool_calls:
                        send_no_worker_notices(conn, name, calls, conversation_id, surface, at_ms)
                for note in (
                    take_expired_claim_reminder(conn, conversation_id, at_ms),
                    take_english_name_nudge(conn, surface),
                ):
                    if note:
                        contexts.append(note)
                lead = take_lead_role(conn, config, surface, conversation_id)
                if lead and give_roles:
                    parts += convert_lead_to_parts(lead, config)
                if take_assistant_role(conn, config, surface, conversation_id) and give_roles:
                    parts += convert_assistant_to_parts(conn, config)
                elif worker_compacted and not lead and give_roles:
                    # A worker read the constitution in its brief; compaction drops it, so it comes back here.
                    parts.append(read_constitution_part())
            packed = pack_parts([*parts, *(Part(c) for c in contexts)])
            if owner and conversation_id and packed.room < _MAIL_MIN_ROOM:
                # Taking mail marks it offered; with no room it waits for the next event instead.
                leftover = True
                # Its older unread ones wait with it, in order; other mail stays unoffered.
                older = take_user_messages(conn, conversation_id, at_ms) if typed else ()
                packed = add_parts(packed, merge_user_messages(waiting_user, older, typed))
                save_later_parts(conn, conversation_id, packed.later)
            elif owner and conversation_id:
                # Notices and mail share the inbox budget; roles and notes stay outside it, as their own memory.
                spent = sum(len(c.encode()) + 2 for c in contexts)
                budget = min(INJECT_BUDGET_BYTES - spent, packed.room)
                release_dead_typing_claims(conn, at_ms, conversation_id)
                delivery = take_delivery(conn, conversation_id, at_ms, starting, budget_bytes=budget)
                # The user's words still waiting, unread, given again and typed, oldest message first.
                packed = add_parts(packed, merge_user_messages(waiting_user, delivery.user_messages, typed))
                if delivery.context:
                    packed = add_part(packed, Part(delivery.context, "your bridge messages", "bridge inbox"))
                leftover = delivery.leftover
                save_later_parts(conn, conversation_id, packed.later)
            else:
                packed = add_parts(packed, merge_user_messages(waiting_user, typed))
                if conversation_id and packed.later:
                    save_later_parts(conn, conversation_id, take_later_parts(conn, conversation_id) + packed.later)
            if conversation_id:
                mark_user_parts_shown(conn, conversation_id, packed.shown, at_ms)
            # Waiting parts must reach the very next tool result, not one 30 s later.
            hint_due = next_hint_epoch(leftover or bool(packed.later))
            if counts_tool_calls and hint_due != HINT_SENT:
                # Every one of a lead's tool calls must reach Python to be counted.
                hint_due = int(time.time())
            if conversation_id and is_near_threshold(
                conn, conversation_id, config.compact_at_tokens, _find_window_share(conn, surface)
            ):
                # Close to the warning, one long tool run could reach compaction between 30 s checks.
                hint_due = int(time.time())
        if measure:
            record_hook_run(conn, event, instance_id, at_ms, None if caller is None else event_ns)
    if start_recorded and conversation_id:
        try:
            clear_pending_start(conversation_id)
        except OSError:
            log_error("start-pending", traceback.format_exc())
    if hint_due is not None and caller is None:
        try:
            write_hint(pid, hint_due)
        except OSError:
            log_error("hint", traceback.format_exc())
    for message_id, recipient in sent_mail:
        try:
            if recipient.pid:
                write_hint(recipient.pid, HINT_SENT)
            spawn_typed_delivery(message_id, [recipient])
        except OSError:
            log_error("hook mail", traceback.format_exc())
    keep = map_packed_to_keep_status(restored, packed)
    if (
        drive
        and conversation_id
        and instance_id
        and not spawn_compact_drive(drive, instance_id, conversation_id, keep, reopened=reopened > 0)
    ):
        try:
            with transaction(conn):
                give_up_driving(conn, conversation_id)
        except sqlite3.Error:
            log_error("compact-drive", traceback.format_exc())
    text = packed.text if packed else "\n\n".join(contexts)
    # A tab outside Guild is registered as any other but told nothing; sends to it are refused.
    tab = None if surface else env.get("AGTERM_SESSION_ID")
    if (text or stop_reason) and find_outside_guild_refusal(conn, config, surface or env.get("AGTERM_PANE_ID"), tab):
        text, stop_reason = "", None
    output = convert_context_to_hook_output(event, cap_context(text)) if text else ""
    if stop_reason:
        output = json.dumps({"decision": "block", "reason": stop_reason})
    return HookResult(instance_id, output, "ok", pin_conversation, hint_due)


def send_no_worker_notices(
    conn: sqlite3.Connection, lead_name: str, calls: int, conversation_id: str, surface: str | None, at_ms: int
) -> None:
    """Tells the lead, whose own hook delivers it now."""
    system = Party(SYSTEM_CONVERSATION, "bridge")
    row = conn.execute("SELECT handle FROM surfaces WHERE surface = ?", (surface,)).fetchone()
    lead = resolve_tab(conn, conversation_id, str(row["handle"] or lead_name.lower()))
    text = f"{calls} tool calls in your tab since your last worker: hand the rest to a worker, or say why not."
    send_message(conn, system, [lead], "info", text, at_ms)


def record_made_up_start(
    conn: sqlite3.Connection, conversation_id: str, pending: PendingStart, observed: ObserveResult, surface: str | None
) -> Part | None:
    """Records a start its own hook could not; returns the saved list when it has not reached the session yet."""
    forget_lead_role(conn, surface)
    forget_assistant_role(conn, surface)
    set_start_source(conn, conversation_id, pending.source)
    previous = observed.previous_conversation_id
    if pending.source == "clear" and previous and previous != conversation_id:
        reopen_before_clear(conn, previous)
        retarget_open_messages(conn, previous, conversation_id, observed.instance_id)
    if pending.source != "compact":
        return None
    reset_after_compaction(conn, conversation_id, pending.at_ms)
    # The session moves again by itself, so a compaction bridge drove ends here, a "continue" not yet typed with it.
    for phase in (PHASE_COMPACTING, PHASE_CONTINUE, PHASE_REQUESTED):
        take_phase(conn, conversation_id, phase, None)
    kept = None if pending.shown else load_keep(conn, conversation_id)
    return convert_keep_to_part(kept[0], kept[1], pending.at_ms) if kept else None


@contextmanager
def _settle_taken_start(conversation_id: str | None, taken: Callable[[], TakenStart | None]) -> Generator[None]:
    """A start taken for making up is done once its transaction commits; otherwise it goes back for the next hook."""
    try:
        yield
    except BaseException:
        if (start := taken()) is not None and conversation_id:
            try:
                put_back_taken_start(conversation_id, start)
            except OSError:
                log_error("start-pending", traceback.format_exc())
        raise
    if (start := taken()) is not None:
        try:
            finish_taken_start(start)
        except OSError:
            log_error("start-pending", traceback.format_exc())


def handle_failed_start(
    conn: sqlite3.Connection, payload: dict[str, object], env: Mapping[str, str], config: Config, event_ns: int
) -> HookResult:
    """A start the database could not record: its parts are read without the write lock and given now, and the
    conversation's next hook records it. If even reading fails, the session is told where its context is."""
    conversation_id = _str(payload, "session_id")
    pid_text = env.get("CLAUDE_PID", "")
    proc_start = process_start_ms(int(pid_text)) if pid_text.isdigit() else None
    if not conversation_id or proc_start is None:
        return HookResult(None, "", "error")
    pid = int(pid_text)
    instance_id = make_instance_id(pid, proc_start)
    proc = process_args(pid)
    nested = proc is not None and is_nested_agent(pid, proc.env, proc.argv)
    observed_surface = None if nested else map_env_to_surface(env)
    surface = observed_surface.surface if observed_surface else None
    source = _str(payload, "source") or "startup"
    at_ms = event_ns // 1_000_000
    pending = PendingStart(source, at_ms, False, [])
    text = UNREADABLE_START_LINE
    drive_keep: str | None = None
    try:
        parts = read_start_parts(conn, config, surface, conversation_id, source, at_ms)
        packed = pack_parts(parts)
        pending = PendingStart(source, at_ms, True, packed.later)
        text = packed.text
        if source == "compact" and read_phase(conn, conversation_id) == PHASE_COMPACTING:
            kept = next((p for p in parts if p.command == KEEP_COMMAND), None)
            drive_keep = map_packed_to_keep_status(kept, packed)
    except Exception:
        log_error("hook SessionStart fallback", traceback.format_exc())
        # The drive types only into a compaction it started, so with the phase unread it may still be ours.
        drive_keep = "unread" if source == "compact" else None
    try:
        write_pending_start(conversation_id, pending)
        # The next tool result must reach Python to record the start, not one 30 s later.
        write_hint(pid, int(time.time()))
    except OSError:
        log_error("start-pending", traceback.format_exc())
    if drive_keep and not nested and map_env_to_can_drive(env):
        spawn_compact_drive("continue", instance_id, conversation_id, drive_keep, claim=True)
    pin = not nested and source in _PIN_SOURCES and bool(env.get("AGTERM_SESSION_ID"))
    output = convert_context_to_hook_output("SessionStart", cap_context(text)) if text else ""
    return HookResult(instance_id, output, "fallback", conversation_id if pin else None)


SKIP_REPLY_MAX_LINES = 3


def take_answers_reminder(
    conn: sqlite3.Connection,
    config: Config,
    conversation_id: str,
    surface: str | None,
    reply: str,
    blocked_already: bool,
) -> tuple[str | None, bool]:
    """What the assistant's turn that posted nothing to the feed is told, and whether that stops the turn from ending.
    With `assistant_result_block`, a reply over SKIP_REPLY_MAX_LINES, whatever started the turn: every time, until a
    post. A shorter reply with a link to the owner's own message: with that key once, else a line at its next prompt or
    tool call. The turn's marks stay until it ends for good, so the said-once rule holds."""
    row = conn.execute(
        "SELECT owner_prompt_at, mail_turn_at, owner_reply_lines FROM conversations WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    if row is None or (row["owner_prompt_at"] is None and row["mail_turn_at"] is None):
        return None, False
    answers_owner = row["owner_prompt_at"] is not None
    started_at = int(row["owner_prompt_at"] if answers_owner else row["mail_turn_at"])
    # The longest reply counts: after a block, the last message is only what followed the answer.
    reply_lines = max(int(row["owner_reply_lines"] or 0), sum(1 for line in reply.splitlines() if line.strip()))
    mentions_result = _RESULT_LINK_RE.search(reply) or (config.assistant_result_block and _RESULT_KEY_RE.search(reply))
    unanswered = unposted = False
    if (
        is_assistant_surface(conn, config, surface)
        and not conn.execute(
            "SELECT 1 FROM user_items WHERE from_conversation = ? AND created_at >= ? LIMIT 1",
            (conversation_id, started_at),
        ).fetchone()
    ):
        skipped = conn.execute(
            "SELECT 1 FROM result_skips WHERE conversation_id = ? AND at >= ? LIMIT 1", (conversation_id, started_at)
        ).fetchone()
        unposted = config.assistant_result_block and reply_lines > SKIP_REPLY_MAX_LINES
        unanswered = answers_owner and bool(mentions_result) and not skipped
    blocks = unposted or (unanswered and config.assistant_result_block and not blocked_already)
    if blocks:
        conn.execute(
            "UPDATE conversations SET owner_reply_lines = ? WHERE conversation_id = ?", (reply_lines, conversation_id)
        )
    else:
        conn.execute(
            "UPDATE conversations SET owner_prompt_at = NULL, mail_turn_at = NULL, owner_reply_lines = 0 "
            "WHERE conversation_id = ?",
            (conversation_id,),
        )
    if unposted:
        kind = "" if not config.answers_to_you else " --ask N" if answers_owner else " (--ask N | --fyi)"
        return (
            f"[bridge] A reply of more than {SKIP_REPLY_MAX_LINES} lines needs a post in the same turn, whatever "
            f"started the turn, and cannot end with `bridge post skip`: `bridge post done '<title>' --body - "
            f"[--link URL]{kind}` puts it in {config.owner_name}'s Answers.",
            True,
        )
    if not unanswered or (config.assistant_result_block and blocked_already):
        return None, False
    ask = "--ask N" if config.answers_to_you else "[--ask N]"
    block_ask = " --ask N" if config.answers_to_you else ""
    if config.assistant_result_block:
        return (
            f"[bridge] Your reply to {config.owner_name} carried a link or a PR/issue key and this turn posted nothing "
            f"to the feed: `bridge post done '<title>' --body - --link URL{block_ask}` "
            f"puts it in their Answers, or, for a reply of at most {SKIP_REPLY_MAX_LINES} lines, `bridge post skip "
            "'<why this is not a result>'` ends the turn without one.",
            True,
        )
    return (
        f"[bridge] Your reply to {config.owner_name} carried a link and this turn posted nothing to the feed: if it is "
        f"a result they will want again, `bridge post done '<title>' --body - --link URL {ask} [--pin]` puts it "
        "in their Answers. Not a refusal; skip it when it is not a result."
    ), False


def is_harness_prompt(text: str) -> bool:
    return text.lstrip().startswith(_HARNESS_PROMPT_PREFIXES)


def record_hook_run(
    conn: sqlite3.Connection, event: str, instance_id: str, at_ms: int, since_ns: int | None = None
) -> None:
    """Records wall time since this process started, so interpreter start-up and lock waits are included; for a host
    worker's hook, which runs in the service, since_ns is when it happened on the host."""
    duration_us = (time.time_ns() - since_ns) // 1000 if since_ns is not None else process_age_us(os.getpid()) or 0
    cursor = conn.execute(
        "INSERT INTO hook_runs (at, event, instance_id, duration_us, outcome) VALUES (?, ?, ?, ?, 'ok')",
        (at_ms, event, instance_id, duration_us),
    )
    if cursor.lastrowid and cursor.lastrowid % 500 == 0:
        conn.execute("DELETE FROM hook_runs WHERE id <= ?", (cursor.lastrowid - _HOOK_RUNS_KEPT,))


def spawn_compact_drive(
    phase: str,
    instance_id: str,
    conversation_id: str,
    keep: str,
    claim: bool = False,
    reopened: bool = False,
    generic_keep: bool = False,
    by_screen: bool = False,
) -> bool:
    # Detached: it waits for the tab to be idle, which happens only after this hook returns.
    argv = [sys.executable, "-m", "bridge", "_compact-drive", phase, instance_id, conversation_id, "--keep", keep]
    flags = [("--claim", claim), ("--reopened", reopened), ("--generic-keep", generic_keep), ("--by-screen", by_screen)]
    try:
        subprocess.Popen(
            [*argv, *(flag for flag, on in flags if on)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        log_error("compact-drive", traceback.format_exc())
        return False
    return True


def spawn_pin_restore(instance_id: str, conversation_id: str) -> None:
    # Detached so the agterm round-trip never counts against hook latency.
    subprocess.Popen(
        [sys.executable, "-m", "bridge", "_pin-restore", instance_id, conversation_id],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def convert_context_to_hook_output(event: str, context: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}})


def map_stdin_to_payload(text: str) -> dict[str, object]:
    raw: object = json.loads(text) if text.strip() else {}
    if not isinstance(raw, dict):
        raise ValueError("hook payload is not a JSON object")
    return cast(dict[str, object], raw)


def _str(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) else None
