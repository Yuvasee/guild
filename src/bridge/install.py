import json
import os
import re
import shlex
import shutil
import time
from pathlib import Path
from typing import cast

from bridge.agent_prefix import LINEAR_WRITE_TOOLS, ROBOT
from bridge.artifacts import ARTIFACT_TOOL, DRIVE_CREATE_TOOL
from bridge.codex import CODEX_INTERRUPT
from bridge.command_rules import list_command_rule_globs
from bridge.config import convert_shell_to_guild_folders, guild_home, state_dir
from bridge.guard import DEFAULT_TRIGGERS, PUSH_TRIGGER, convert_trigger_to_glob
from bridge.hooks import ARTIFACT_HOOK, FILE_HISTORY_HOOK, HOOK_EVENTS, SEND_MESSAGE_TOOL, SKILL_TOOL
from bridge.rewake_marks import WAITER_SCRIPT
from bridge.secret_files import list_secret_dir_globs

HOOK_TIMEOUT_S = 5
# A waiter lives as long as its idle tab; Claude Code ends it with the session.
REWAKE_TIMEOUT_S = 2_000_000
REWAKE_SUMMARY = "bridge mail"
REWAKE_EVENTS = ("SessionStart", "Stop")
_BUSY_MARK_END = '/rewake/$CLAUDE_PID.busy" 2>/dev/null; exit 0'
BUSY_MARK_COMMAND = ': > "${BRIDGE_STATE_DIR:-$HOME/.local/state/bridge}' + _BUSY_MARK_END
_OURS_RE = re.compile(
    r"bridge-hook['\"]?\s+[A-Za-z]+|" + "|".join(re.escape(mark) for mark in (WAITER_SCRIPT, _BUSY_MARK_END))
)
_GUARDED_EVENTS = frozenset({"PostToolUse", "PostToolUseFailure"})
_MATCHERS = {
    "Notification": "permission_prompt",
    "PreToolUse": "|".join(("Bash", ARTIFACT_TOOL, SKILL_TOOL, SEND_MESSAGE_TOOL, *LINEAR_WRITE_TOOLS)),
}
# A robot-prefixed title reaches Python with no claim; a payload may carry the robot raw or JSON-escaped.
_ROBOT_GLOBS = f"*{ROBOT}*|*\\\\ud83e\\\\udd16*"
# So does any gh command that may set or remove a label: which label is the owner's is read in Python.
_LABEL_GLOBS = ("*gh*label*", "*gh*create*-*l*", "*gh*new*-*l*")
_PR_ISSUE_GLOBS = ("*gh*pr*create*", "*gh*pr*new*", "*gh*pr*edit*")
# A comment, review or thread reply on a PR: it may answer a colleague's comment no call handles yet.
_PR_ANSWER_GLOBS = ("*gh*pr*comment*", "*gh*pr*review*", "*gh*api*comments*", "*gh*api*reviews*")
# A gh call that spends core quota: a worker's is refused when the shared quota is low.
_GH_QUOTA_GLOBS = tuple(f"*gh*{sub}*" for sub in ("api", "run", "pr", "issue", "repo", "release", "search"))
# Killing processes by name or pattern is refused whether or not a claim exists.
_KILL_GLOBS = ("*pkill*", "*killall*", "*pgrep*")
# So is an agtermctl session write that names no tab: it would land on the owner's selected tab.
_AGTERM_GLOBS = ("*agtermctl*session*",)
# So is a kubectl, helm or k9s command that names no cluster, and one that changes the machine's default cluster.
# So is a codex exec with no stdin redirected: it hangs waiting on it.
_CODEX_EXEC_GLOBS = ("*codex*exec*", "*codex?e?*")
_CLUSTER_GLOBS = ("*kubectl*", "*kubectx*", "*kubens*", "*helm*", "*k9s*")
# An answer to the owner's card from a shell, or a hand write of the cards' table.
_CARD_ANSWER_GLOBS = ("*api/items/*/answer*", "*api/items/*/reply*", "*sqlite3*user_items*", "*user_items*sqlite3*")
# Claude's login (logout, its keychain entry, /logout typed into a tab), a '!' typed into a tab and AWS permission
# probes are refused too.
# Each names its program; "claude" must not be followed by / or -, as in the payload's transcript path.
_LOGIN_PROBE_GLOBS = (
    "*claude[!/-]*logout*", "*security*-password*laude*", "*agtermctl*logout*", "*tmux*send*logout*", "*aws*simulate-*",
    "*agtermctl*!*", "*tmux*send*!*",
)  # fmt: skip
# So is admin use on GitHub: gh pr merge --admin, a merge through the API, a ruleset or branch protection write.
_ADMIN_GLOBS = ("*gh*merge*admin*", "*gh*admin*merge*", "*gh*api*merge*", "*gh*api*uleset*", "*gh*api*rotection*")
# And gh run watch polling faster than once a minute: the account's API limit is shared.
_RUN_WATCH_GLOBS = ("*gh*run*watch*",)
# A checker piped into a filter loses its exit code; the hook adds a note, it never refuses.
_PIPE_GLOBS = (
    "*pre-commit*", "*pytest*", "*ruff*", "*mypy*", "*pyright*", "*git*commit*", "*npm*", "*pnpm*", "*yarn*",
    "*go*test*", "*cargo*", "*jest*", "*vitest*", "*eslint*", "*tsc*", "*tox*", "*nox*", "*make*",
)  # fmt: skip
# A pipe and a later $?, or a script run, for the exit-status notes; a host's gate has only the first, as the script's
# file is on the Mac's side only.
_STATUS_READ_GLOBS = ("*'|'*'$'[?]*", "*'|'*'${?}'*")
_SCRIPT_RUN_GLOBS = ("*.sh*",)
_AGENT_TYPING_GLOBS = '*agtermctl*session*type*|*sandbox-logins*|*"Warning: truncated output"*'
"""A command typing into a tab: PostToolUse records its text for the stats page. A result holding the sandbox logins
markers, or a Codex result cut too long to check for them: the hook hides them, so a pending hint must not skip it."""
_HEAVY_GLOBS = ("*uv*sync*", "*docker*build*")
"""Heavy jobs the pipe globs miss; only the Mac's gate has them, since a host's own load is not the Mac's."""
_CODEX_READ_GLOBS = ("*git*checkout*", "*git*rebase*", "*git*reset*", "*git*switch*", "*git*pull*")
"""Moves of a worktree's files, refused while Codex reads it; only the Mac's gate has them, as Codex runs there."""
_CLI_LOGIN_GLOBS = (
    "*auth0*", "*gh*auth*login*", "*aws*sso*login*", "*gcloud*auth*login*", "*az*login*", "*vercel*login*",
    "*npm*login*",
)  # fmt: skip
"""A CLI login that can open the owner's browser, refused in a worker tab; only the Mac's gate has them."""
_PYTHON_GLOBS = (
    *_LABEL_GLOBS, *_PR_ISSUE_GLOBS, *_PR_ANSWER_GLOBS, *_GH_QUOTA_GLOBS, *_KILL_GLOBS, *_AGTERM_GLOBS, *_CLUSTER_GLOBS,
    *_CODEX_EXEC_GLOBS, *_LOGIN_PROBE_GLOBS, *_ADMIN_GLOBS, *_RUN_WATCH_GLOBS, *_CARD_ANSWER_GLOBS, *_PIPE_GLOBS,
    *_HEAVY_GLOBS, *_CODEX_READ_GLOBS, *_CLI_LOGIN_GLOBS, *_STATUS_READ_GLOBS, *_SCRIPT_RUN_GLOBS,
    *list_command_rule_globs(),
)  # fmt: skip
# A publish to claude.ai, matched by the tool's own field so a command that names the tool does not start Python; not a
# host glob, since gbridge sends every Artifact call to the Mac.
_ARTIFACT_GLOBS = f"""*'"tool_name":"{ARTIFACT_TOOL}"'*|*'"tool_name": "{ARTIFACT_TOOL}"'*"""
_SKILL_GLOBS = f"""*'"tool_name":"{SKILL_TOOL}"'*|*'"tool_name": "{SKILL_TOOL}"'*"""
_SEND_MESSAGE_GLOBS = f"""*'"tool_name":"{SEND_MESSAGE_TOOL}"'*|*'"tool_name": "{SEND_MESSAGE_TOOL}"'*"""
# A Linear issue or comment may put words in the owner's mouth.
_LINEAR_GLOBS = "|".join(f"""*'"tool_name":"{t}"'*|*'"tool_name": "{t}"'*""" for t in LINEAR_WRITE_TOOLS)

type JsonObject = dict[str, object]


def install_hooks(
    settings_path: Path,
    executable: str,
    waiter_script: Path | None = None,
    secret_dirs: tuple[str, ...] = (),
) -> list[str]:
    """waiter_script, the installed copy of rewake.sh, adds the hooks that deliver mail to an idle tab as a new turn."""
    settings = _load(settings_path)
    hooks = _strip_ours(settings)
    for event in HOOK_EVENTS:
        groups = _groups(hooks, event)
        command = convert_event_to_command(executable, event, secret_dirs)
        group: JsonObject = {"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S}]}
        if event in _MATCHERS:
            group["matcher"] = _MATCHERS[event]
        groups.append(group)
        hooks[event] = groups
    artifact: JsonObject = {
        "matcher": f"{ARTIFACT_TOOL}|{DRIVE_CREATE_TOOL}",
        "hooks": [
            {
                "type": "command",
                "command": f"{_quote_hook(executable)} {ARTIFACT_HOOK}",
                "timeout": HOOK_TIMEOUT_S,
            }
        ],
    }
    hooks["PostToolUse"] = [*_groups(hooks, "PostToolUse"), artifact]
    # Before the tool runs, so the history reaches the model before it edits; its own group, as the shell gate's globs
    # would start Python for many plain reads.
    history: JsonObject = {
        "matcher": "Read|Edit|Write|MultiEdit",
        "hooks": [
            {"type": "command", "command": convert_file_history_to_command(executable), "timeout": HOOK_TIMEOUT_S}
        ],
    }
    hooks["PreToolUse"] = [*_groups(hooks, "PreToolUse"), history]
    if secret_dirs:
        # Its own group: the shell gate's globs would start Python for many plain reads.
        cases = "|".join(list_secret_dir_globs(secret_dirs, quote=True))
        read = f"""p=$(cat); case "$p" in {cases}) printf '%s' "$p" | {_quote_hook(executable)} PreToolUse;; esac"""
        entry: JsonObject = {"type": "command", "command": read, "timeout": HOOK_TIMEOUT_S}
        hooks["PreToolUse"] = [*_groups(hooks, "PreToolUse"), {"matcher": "Read|Grep", "hooks": [entry]}]
    if waiter_script is not None:
        for event, group in map_waiter_to_hook_groups(waiter_script, executable).items():
            hooks[event] = [*_groups(hooks, event), group]
    settings["hooks"] = hooks
    _save(settings_path, settings)
    return list(HOOK_EVENTS)


CODEX_HOOK_EVENTS = (
    "SessionStart", "UserPromptSubmit", "Stop", "SessionEnd", "PostToolUse", "PreToolUse", CODEX_INTERRUPT,
)  # fmt: skip
"""Codex has no Notification, StopFailure or PostToolUseFailure, and no rewake waiter: `codex queue` reaches its idle
tab."""
CODEX_CAPPED_TIMEOUT_S = 3
"""Codex cuts a longer SessionEnd or Interrupt hook to this and says so at every start."""


def install_codex_hooks(codex_home: Path, executable: str, secret_dirs: tuple[str, ...] = ()) -> Path:
    """Into the Codex home's hooks.json, which Codex reads in Claude Code's format; hooks that are not bridge's stay.
    No matcher: the shell gate looks at every tool's payload itself, and a matcher naming no Codex tool would leave the
    guard off unseen."""
    path = codex_home / "hooks.json"
    settings = _load(path)
    hooks = _strip_ours(settings)
    for event in CODEX_HOOK_EVENTS:
        command = convert_event_to_command(executable, event, secret_dirs)
        timeout = CODEX_CAPPED_TIMEOUT_S if event in ("SessionEnd", CODEX_INTERRUPT) else HOOK_TIMEOUT_S
        entry: JsonObject = {"type": "command", "command": command, "timeout": timeout}
        hooks[event] = [*_groups(hooks, event), {"hooks": [entry]}]
    settings["hooks"] = hooks
    _save(path, settings)
    return path


def map_waiter_to_hook_groups(waiter_script: Path, executable: str) -> dict[str, JsonObject]:
    """A waiter starts with the session and at each turn's end; a prompt marks the tab busy, in the shell alone."""
    wait = f"{_build_guild_home_env()}sh {shlex.quote(str(waiter_script))} {shlex.quote(executable)}"
    groups: dict[str, JsonObject] = {
        event: {
            "hooks": [
                {
                    "type": "command",
                    "command": f"{wait} {event}",
                    "asyncRewake": True,
                    "rewakeSummary": REWAKE_SUMMARY,
                    "timeout": REWAKE_TIMEOUT_S,
                }
            ]
        }
        for event in REWAKE_EVENTS
    }
    groups["UserPromptSubmit"] = {
        "hooks": [
            {"type": "command", "command": convert_shell_to_guild_folders(BUSY_MARK_COMMAND), "timeout": HOOK_TIMEOUT_S}
        ]
    }
    return groups


def _build_guild_home_env() -> str:
    """So a Claude started without GUILD_HOME still writes to the Guild whose hooks it runs."""
    home = guild_home()
    return f"env GUILD_HOME={shlex.quote(str(home))} " if home else ""


def _quote_hook(executable: str) -> str:
    return f"{_build_guild_home_env()}{shlex.quote(executable)}"


def convert_file_history_to_command(executable: str) -> str:
    """Every Read and Edit passes here and Python takes 0.2 s to start, so a file the hook has settled for this
    session leaves a marker the shell finds first. The key is the payload's last session_id and file_path text; the
    hook is right without the marker, which only saves the start."""

    def field(name: str) -> str:
        return f"""$(printf '%s' "$p" | sed -n 's/.*"{name}" *: *"\\([^"]*\\)".*/\\1/p')"""

    return (
        f"p=$(cat); s={field('session_id')}; f={field('file_path')}; m=; "
        '[ -n "$s" ] && [ -n "$f" ] && '
        """m="${TMPDIR:-/tmp}/bridge-file-history/$(printf '%s\\n%s' "$s" "$f" | cksum | cut -d' ' -f1)"; """
        '[ -n "$m" ] && [ -f "$m" ] && exit 0; '
        f"""printf '%s' "$p" | BRIDGE_FILE_HISTORY_MARKER="$m" {_quote_hook(executable)} {FILE_HISTORY_HOOK}; exit 0"""
    )


def convert_event_to_command(executable: str, event: str, secret_dirs: tuple[str, ...] = ()) -> str:
    direct = f"{_quote_hook(executable)} {event}"
    if event == "PreToolUse":
        # Every shell command passes through here; Python starts only for a robot (a title to check), a push (an empty
        # file to refuse) or, if a claim exists, for text that could match a trigger.
        cases = "|".join(convert_trigger_to_glob(t) for t in DEFAULT_TRIGGERS)
        # exec in a pipeline replaces only its subshell, so exit before the claims gate runs the hook again.
        run = f"printf '%s' \"$p\" | {direct}; exit 0;;"
        push = convert_trigger_to_glob(PUSH_TRIGGER)
        secret = list_secret_dir_globs(secret_dirs, quote=True)
        always = "|".join([
            _ROBOT_GLOBS, _ARTIFACT_GLOBS, _SKILL_GLOBS, _SEND_MESSAGE_GLOBS, _LINEAR_GLOBS, push, *_PYTHON_GLOBS,
            *secret,
        ])  # fmt: skip
        return convert_shell_to_guild_folders(
            f'p=$(cat); case "$p" in {always}) {run} esac; '
            '[ -f "${BRIDGE_STATE_DIR:-$HOME/.local/state/bridge}/claims-active" ] || exit 0; '
            f'case "$p" in {cases}) {run} esac; exit 0'
        )
    if event not in _GUARDED_EVENTS:
        return direct
    # Tool hooks fire constantly; a shell test of the hint file keeps the common case to a few ms.
    due = convert_shell_to_guild_folders(
        'h="${BRIDGE_STATE_DIR:-$HOME/.local/state/bridge}/hints/$CLAUDE_PID"; '
        '{ [ ! -f "$h" ] || { read -r due < "$h"; [ "$(date +%s)" -ge "${due:-0}" ]; }; }'
    )
    if event == "PostToolUse":
        # Text an agent typed into a tab is recorded, and sandbox logins are hidden, whatever the hint says.
        return (
            f'p=$(cat); case "$p" in {_AGENT_TYPING_GLOBS}) ;; *) {due} || exit 0;; esac; '
            f"printf '%s' \"$p\" | {direct}; exit 0"
        )
    return f"{due} && exec {direct}; exit 0"


def list_guard_globs(secret_dirs: tuple[str, ...] = ()) -> list[str]:
    """The shell guard's gate: a command matching none of these cannot push, merge, set a robot-prefixed title, change
    a label, open or edit a PR, comment on one, kill processes by name, reach a Kubernetes cluster, touch Claude's
    login, probe AWS permissions, use admin rights on GitHub, watch a run, meet a rule of command_rules.toml or name
    a secret directory."""
    # The host's gate matches a literal pipe, so a checker run without one is not sent to the Mac.
    skipped = (
        *_PIPE_GLOBS, *_HEAVY_GLOBS, *_CODEX_READ_GLOBS, *_CLI_LOGIN_GLOBS, *_STATUS_READ_GLOBS, *_SCRIPT_RUN_GLOBS,
    )  # fmt: skip
    plain = [g for g in _PYTHON_GLOBS if g not in skipped]
    return [
        *(convert_trigger_to_glob(t) for t in DEFAULT_TRIGGERS),
        f"*{ROBOT}*",
        *plain,
        *(f"{g}|*" for g in _PIPE_GLOBS),
        "*|*$[?]*",
        "*|*${?}*",
        *list_secret_dir_globs(secret_dirs),
    ]


def uninstall_hooks(settings_path: Path) -> None:
    settings = _load(settings_path)
    settings["hooks"] = _strip_ours(settings)
    _save(settings_path, settings)


def find_hook_executable() -> str:
    found = shutil.which("bridge-hook")
    if found is None:
        raise RuntimeError("bridge-hook is not on PATH; install with `uv tool install -e <repo>`")
    return found


def _strip_ours(settings: JsonObject) -> JsonObject:
    raw_hooks = settings.get("hooks", {})
    hooks: JsonObject = dict(cast(JsonObject, raw_hooks)) if isinstance(raw_hooks, dict) else {}
    for event in list(hooks):
        kept_groups: list[object] = []
        for group in _groups(hooks, event):
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            group_obj = cast(JsonObject, group)
            raw_entries = group_obj.get("hooks", [])
            entries = cast(list[object], raw_entries) if isinstance(raw_entries, list) else []
            kept = [e for e in entries if not _is_ours(e)]
            if kept:
                kept_groups.append({**group_obj, "hooks": kept})
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]
    return hooks


def _is_ours(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    command = cast(JsonObject, entry).get("command")
    return isinstance(command, str) and bool(_OURS_RE.search(command))


def _groups(hooks: JsonObject, event: str) -> list[object]:
    raw = hooks.get(event, [])
    return list(cast(list[object], raw)) if isinstance(raw, list) else []


def _load(path: Path) -> JsonObject:
    if not path.exists():
        return {}
    raw: object = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"{path} is not a JSON object")
    return cast(JsonObject, raw)


def _save(path: Path, settings: JsonObject) -> None:
    if path.exists():
        backups = state_dir() / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backups / f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}")
    tmp = path.with_name(f".{path.name}.bridge-tmp")
    tmp.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
