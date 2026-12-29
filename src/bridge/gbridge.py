#!/usr/bin/env python3
# gbridge: installed by bridge
"""bridge for a worker on a remote host: talks to the Mac's bridge through the worker tab's ssh tunnel.

Standard library only. Not named bridge: on Linux that is the network tool.
"""

import contextlib
import fcntl
import fnmatch
import io
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

COMMANDS = (
    "send", "reply", "ack", "done", "decline", "focus", "keep", "inbox", "show", "claim", "renew", "release", "who",
    "claims",
)  # fmt: skip
HOOK_TIMEOUT_S = 10
# Above what Claude Code wrote after its retry line in the stops seen (51 kB).
SAFETY_STOP_TAIL_MAX = 1024 * 1024
CLI_TIMEOUT_S = 60
TEXT_MAX_CHARS = 65_536
# Only what the Mac's hook handler reads; a tool result can be megabytes and the tunnel is slow.
HOOK_FIELDS = (
    "session_id", "cwd", "prompt", "last_assistant_message", "agent_id", "prompt_id", "source", "reason",
    "hook_event_name", "notification_type", "message", "error",
)  # fmt: skip
GATED_EVENTS = ("PostToolUse", "PostToolUseFailure")
# Only states that carry no mail: a replayed prompt hook would take messages whose text nobody reads.
REPLAYED_EVENTS = ("Stop", "SessionEnd", "Notification")
PENDING_FILE = "pending-hook.json"
OUTBOX_DIR = "outbox"
SAVED_COMMANDS = ("send", "reply")
REPLAY_EVERY_S = 20
REPLAY_FOR_S = 24 * 3600
UNREACHABLE_EXIT = 75
# Under the 120 s Claude's Bash tool gives a command by default, so the worker reads the final answer.
WRITE_RETRY_FOR_S = 100
WRITE_RETRY_DELAYS_S = (2, 4, 8, 15, 30)
# Claude gives the hook 15 s and runs the command if it times out; the guard must answer, or refuse, before then.
GUARD_TIMEOUT_S = 10
GUARD_DEADLINE_S = 12
GUARD_COMMAND_MAX_CHARS = 200_000
GLOBS_FILE = "guard-globs.json"
ROOTS_FILE = "readable-roots.json"
ACTIONLINT_ON_FILE = "actionlint-on"
SCRIPT_CHECK_ON_FILE = "script-check-on"
# A bigger script, one nested deeper, or a command that runs more scripts, is refused unread; the text sent to
# the Mac is capped by GUARD_COMMAND_MAX_CHARS.
SCRIPT_MAX_BYTES = 256_000
SCRIPT_MAX_DEPTH = 3
SCRIPT_MAX_COUNT = 20
_SHELLS = ("sh", "bash", "zsh", "dash", "ksh")
_ROBOT = "\U0001f916"
# bridge.guard.DEFAULT_TRIGGERS as globs: a script whose text matches one goes to the Mac's guard.
_TRIGGER_GLOBS = (
    "*git*push*", "*gh*pr*merge*", "*gh*pr*close*", "*gh*pr*update-branch*", "*gh*api*merge*", "*gh*api*pulls*",
    "*gh*api*issues*", "*gh*api*graphql*", "*gh*api*git/refs*", "*gh*stack*merge*",
)  # fmt: skip
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SUBSTITUTION_RE = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")
_VARIABLE_RE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
_COMMAND_START_KEYWORDS = frozenset({"if", "then", "else", "elif", "while", "until", "do", "{", "}", "!"})
# Programs that run the command after them; each option listed takes the next word.
_WRAPPER_VALUE_OPTIONS: dict[str, tuple[str, ...]] = {
    "timeout": ("-s", "-k", "--signal", "--kill-after"), "gtimeout": ("-s", "-k", "--signal", "--kill-after"),
    "env": ("-u", "-C", "--unset", "--chdir"),
    "nice": ("-n", "--adjustment"), "nohup": (), "time": ("-f", "-o"), "command": (), "exec": ("-a",),
    "sudo": ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T"),
    "xargs": ("-I", "-n", "-L", "-P", "-s", "-d", "-E", "-a"), "stdbuf": ("-i", "-o", "-e"), "caffeinate": ("-t", "-w"),
    "watch": ("-n", "-q", "--interval"), "parallel": ("-j", "-S", "-N", "-L", "-I"), "setsid": (),
}  # fmt: skip
# bridge.workflow_lint's LINT_TIMEOUT_S, for the whole lint: under the guard's 12 s alarm, with room for the Mac's
# answer.
LINT_TIMEOUT_S = 4
# A command's cd and git -C directories whose checkouts go with a guard check; more than this are not read.
GUARD_CHECKOUTS_MAX = 8
_GITHUB_RE = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
_SECTION_RE = re.compile(r'^\[\s*([A-Za-z0-9.-]+)\s*(?:"((?:[^"\\]|\\.)*)")?\s*\]')
_KEY_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)\s*(?:=\s*(.*))?$")
SYSTEM_CONFIG = "/etc/gitconfig"
_QUOTING_RE = re.compile(r"[\"'\\]")
_QUOTED_TILDE_RE = re.compile(r"[\"'\\]~|~[^/\s]*[\"'\\]")
# <<WORD, <<-WORD, <<\WORD, <<'ANY TEXT' or <<"ANY TEXT", but not a <<< here-string.
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|\\?([A-Za-z_][\w.-]*))")
_REDIRECT_RE = re.compile(r"(?<!<)<<(?!<)")
_REPO_ENV_RE = re.compile(r"^(GH_REPO|GH_HOST|GIT_DIR|GIT_WORK_TREE|GIT_COMMON_DIR|GIT_NAMESPACE|GIT_CONFIG\w*)$")
# bridge.agent_prefix.LINEAR_ISSUE_TOOLS: their titles get the Mac's title check.
LINEAR_ISSUE_TOOLS = (
    "mcp__claude_ai_Linear__save_issue",
    "mcp__claude_ai_Linear__CreateIssue",
    "mcp__claude_ai_Linear__UpdateIssue",
    "mcp__claude_ai_Linear__BulkUpdateIssue",
)
# git before 2.44 lets these take a branch another worktree has checked out, leaving that worktree on the old commit.
_FORCED_SWITCH_RE = re.compile(
    r"\bgit\b[^;&|\n]*?\b(?:checkout|switch)\b[^;&|\n]*?\s(?:-[BC]|--force-create)[\s=]+([^\s;&|()]+)"
)
_OTHER_WORKTREES_RE = re.compile(r"\bgit\b[^;&|\n]*?\b(?:checkout|switch)\b[^;&|\n]*?\s--ignore-other-worktrees\b")
_COMMIT_RE = re.compile(r"\bgit\b[^;&|\n]*?\scommit\b")
LOCAL_GIT_TIMEOUT_S = 3
# bridge.empty_files: the Mac decides which added empty files a push refuses; this side only runs git.
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
PLAIN_MESSAGE_HINT = (
    " A gbridge send or reply alone in its command, its text in quotes with no $( ) or backtick the shell would run, "
    "runs now and is saved for the Mac."
)
_PUSH_RE = re.compile(r"\bpush\b")
PR_CREATE_RE = re.compile(r"\bpr\b.*\b(?:create|new)\b", re.S)
_PR_BASE_RE = re.compile(r"(?:^|\s)(?:--base|-B)(?:=|\s+)([^\s;|&)]+)")


# One gbridge send or reply and nothing else the shell would run: inside "..." no $ or backtick, outside quotes no
# operator, glob or line break. It cannot push, so it needs no guard when the Mac is away.
_PLAIN_WORD = r"""(?:[\w.,:/@%+=-]|\\[^\n]|'[^']*'|"(?:[^"\\$`]|\\[\s\S])*")+"""
_PLAIN_MESSAGE_RE = re.compile(rf"[ \t]*gbridge[ \t]+(?:send|reply)(?:[ \t]+{_PLAIN_WORD})*[ \t\n]*")


class GuardDeadline(Exception):
    """Not an OSError: a file read that the alarm interrupts must not swallow it."""


def main(argv: list[str]) -> int:
    directory = os.environ.get("GBRIDGE_DIR")
    if not directory:
        print("gbridge: GBRIDGE_DIR is not set; gbridge works only inside a bridge host worker", file=sys.stderr)
        return 2
    home = Path(directory)
    if argv == ["hook", "PreToolUse"]:
        run_guard(home)
        return 0
    if argv[:1] == ["hook"] and len(argv) == 2:
        run_hook(home, argv[1])
        return 0
    if argv == ["_replay"]:
        replay_pending(home)
        return 0
    if argv == ["_flush"]:
        flush_saved_messages(home)
        return 0
    request_id = ""
    if argv[:1] == ["--request-id"] and len(argv) > 1:
        request_id, argv = argv[1], argv[2:]
    if not argv or argv[0] not in COMMANDS or not re.fullmatch(r"[0-9a-f]{0,32}", request_id):
        print(f"usage: gbridge {{{','.join(COMMANDS)}}} ...  (the same arguments as bridge)", file=sys.stderr)
        return 2
    stdin = sys.stdin.read() if reads_stdin(argv) else ""
    if is_write(argv):
        return send_write(home, argv, stdin, request_id or uuid.uuid4().hex)
    try:
        answer = post(home, "/cli", {"argv": argv, "stdin": stdin}, CLI_TIMEOUT_S)
    except OSError as exc:
        print(
            f"gbridge: the Mac's bridge is not reachable ({exc}). The tab's ssh tunnel is down: the Mac may be "
            "asleep or offline. Your work here goes on; retry later.",
            file=sys.stderr,
        )
        return UNREACHABLE_EXIT
    return print_answer(answer)


def print_answer(answer: dict[str, Any]) -> int:
    sys.stdout.write(str(answer.get("stdout") or ""))
    sys.stderr.write(str(answer.get("stderr") or ""))
    code = answer.get("code")
    return code if isinstance(code, int) else 1


def is_write(argv: list[str]) -> bool:
    """Retried while the Mac is away; focus is not, as a newer one replaces it anyway."""
    if argv[0] == "keep":
        return "--show" not in argv
    return argv[0] in ("send", "reply", "ack", "done", "decline")


def send_write(home: Path, argv: list[str], stdin: str, request_id: str) -> int:
    """Every try carries one id, which the Mac runs once: a try that timed out after it arrived is not run again.
    A send or reply the Mac cannot take is saved here and delivered later under the same id."""
    # A "-" text is on stdin, which is not sent: saved, it could only be refused later.
    saves = argv[0] in SAVED_COMMANDS and "-" not in argv
    if saves and list_saved_messages(home):
        flush_saved_messages(home)
        if list_saved_messages(home):
            return keep_message(home, argv, request_id, "earlier saved messages still wait")
    started = time.monotonic()
    deadline = started + WRITE_RETRY_FOR_S
    delays = iter(WRITE_RETRY_DELAYS_S)
    answer: dict[str, Any] | None = None
    error: Exception | None = None

    def out_of_time(signum: int, frame: object) -> None:
        raise GuardDeadline(f"no answer in {WRITE_RETRY_FOR_S} s")

    # urlopen's timeout bounds each read, not the request: a trickling answer would run past the window.
    previous = signal.signal(signal.SIGALRM, out_of_time)
    signal.setitimer(signal.ITIMER_REAL, WRITE_RETRY_FOR_S)
    try:
        while answer is None:
            try:
                answer = post_write(home, argv, stdin, request_id, deadline - time.monotonic())
            except OSError as exc:
                error = exc
                delay = next(delays, WRITE_RETRY_DELAYS_S[-1])
                if time.monotonic() + delay >= deadline:
                    break
                time.sleep(delay)
    except GuardDeadline as exc:
        error = exc
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    if answer is not None:
        return print_answer(answer)
    if saves:
        return keep_message(home, argv, request_id, str(error))
    again = shlex.join(["gbridge", "--request-id", request_id, *argv])
    print(
        f"gbridge: delivery not confirmed: no answer from the Mac's bridge for {round(time.monotonic() - started)} s "
        f"({error}); the Mac may be asleep or offline. Your work here goes on. Run this exact command again later"
        f"{' with the same input' if stdin else ''}. It is safe to repeat within a day, as the Mac runs this id "
        f"once, unless the Mac's bridge restarted meanwhile; then check before repeating:\n{again}",
        file=sys.stderr,
    )
    return UNREACHABLE_EXIT


def keep_message(home: Path, argv: list[str], request_id: str, why: str) -> int:
    save_message(home, argv, request_id)
    start_replay(home)
    print(
        f"gbridge: the Mac cannot take this now ({why}), so this message is saved here and will be delivered when the "
        "Mac is back. Do not send it again."
    )
    return 0


def save_message(home: Path, argv: list[str], request_id: str) -> None:
    outbox = home / OUTBOX_DIR
    outbox.mkdir(mode=0o700, exist_ok=True)
    message = {"worker": (home / "worker").read_text().strip(), "argv": argv, "id": request_id,
               "written_at": time.time()}  # fmt: skip
    name = f"{time.time_ns():020d}-{request_id}"
    tmp = outbox / f".{name}"
    tmp.write_text(json.dumps(message))
    tmp.replace(outbox / f"{name}.json")


def list_saved_messages(home: Path) -> list[Path]:
    """Oldest first."""
    return sorted((home / OUTBOX_DIR).glob("[!.]*.json"))


def flush_saved_messages(home: Path) -> None:
    """Delivers in order and stops at the first one the Mac did not run; one bridge refuses is set aside."""
    if not list_saved_messages(home):
        return
    with (home / "outbox.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in list_saved_messages(home):
            message = json.loads(path.read_text())
            try:
                answer = post_write(
                    home, message["argv"], "", message["id"], CLI_TIMEOUT_S, written_at=message["written_at"]
                )
            except OSError:
                return
            if answer.get("code") == 0:
                path.unlink()
            elif answer.get("code") == 2 and "http_status" not in answer:
                log(home, f"saved message refused, kept as {path.stem}.refused: {answer.get('stderr')}")
                path.rename(path.with_suffix(".refused"))
            else:
                return


def post_write(
    home: Path, argv: list[str], stdin: str, request_id: str, timeout: float, written_at: float | None = None
) -> dict[str, Any]:
    """OSError when the command may not have run: no answer, a cut one, or bridge failing on the Mac."""
    import http.client

    body: dict[str, Any] = {"argv": argv, "stdin": stdin, "id": request_id}
    if written_at is not None:
        body["written_at"] = written_at
    try:
        answer = post(home, "/cli", body, max(1.0, min(CLI_TIMEOUT_S, timeout)))
    except (http.client.HTTPException, ValueError) as exc:
        raise OSError(f"a broken answer: {type(exc).__name__}") from exc
    if int(answer.get("http_status") or 0) >= 500:
        raise OSError(f"bridge failed on the Mac ({answer['http_status']})")
    return answer


def reads_stdin(argv: list[str]) -> bool:
    """Only `keep` without its text: Claude's Bash tool can leave stdin open, and reading it would wait forever."""
    return argv[0] == "keep" and "--show" not in argv and all(arg.startswith("-") for arg in argv[1:])


def run_guard(home: Path) -> None:
    """The Mac's guard for a Bash command or a Linear issue title. Fails closed: what it has not passed is refused."""

    expired = False

    def out_of_time(signum: int, frame: object) -> None:
        nonlocal expired
        expired = True
        raise GuardDeadline(f"no answer in {GUARD_DEADLINE_S}s")

    signal.signal(signal.SIGALRM, out_of_time)
    signal.alarm(GUARD_DEADLINE_S)
    try:
        raw: Any = json.loads(sys.stdin.read() or "{}")
        payload = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
        raw_input: Any = payload.get("tool_input")
        tool_input = cast(dict[str, Any], raw_input) if isinstance(raw_input, dict) else {}
        tool = payload.get("tool_name")
        publish = tool == "Artifact"
        linear = tool in LINEAR_ISSUE_TOOLS
        field = "command" if tool == "Bash" else "title" if linear else None
        text = tool_input.get(field) if field else None
        if linear and isinstance(text, list):
            # BulkUpdateIssue's title is a list of operations.
            text = "\n".join(str(op.get("value")) for op in cast(list[dict[str, Any]], text))
        cwd = payload.get("cwd")
        scripts: list[dict[str, str]] = []
        if field == "command" and isinstance(text, str) and isinstance(cwd, str):
            refusal = find_worktree_refusal(text, cwd)
            if refusal is None and (home / SCRIPT_CHECK_ON_FILE).exists():
                scripts, refusal = list_scripts_to_check(text, cwd)
            if refusal:
                write_denial(refusal)
                return
        # A Linear create is always checked on the Mac (it needs a basis), whatever its title matches; so is an
        # assignee other than the session's own user.
        creates = linear and (
            tool == "mcp__claude_ai_Linear__CreateIssue"
            or (tool == "mcp__claude_ai_Linear__save_issue" and not tool_input.get("id"))
            or tool_input.get("assignee") not in (None, "", "me")
        )
        globs = read_globs(home)
        if (
            not publish
            and not creates
            and not scripts
            and (not isinstance(text, str) or not may_need_guard(globs, text))
        ):
            return
        if isinstance(text, str) and len(text) > GUARD_COMMAND_MAX_CHARS:
            write_denial(f"this {field} is over {GUARD_COMMAND_MAX_CHARS} characters, too long for bridge's guard to "
                         "check; split it, keeping any push or merge in a short command of its own.")  # fmt: skip
            return
        body = {
            "event": "PreToolUse",
            "payload": {
                "session_id": payload.get("session_id"), "cwd": cwd, "tool_name": tool,
                "tool_input": (tool_input if linear else {field: text})
                if field
                else {},
            },
            "checkouts": read_guard_checkouts(home, text, cwd, lambda: expired)
            if field == "command" and isinstance(text, str) and isinstance(cwd, str)
            else [],
            "home": os.path.expanduser("~"),
            "real_roots": read_real_roots(home),
            "scripts": scripts,
        }  # fmt: skip
        try:
            answer = post(home, "/hook", body, GUARD_TIMEOUT_S)
        except OSError as exc:
            # A checker piped into a filter matches only to get a note, never a refusal: with the Mac away it runs, as
            # does any command no refusing glob matches; one that also matches a push or merge glob stays refused.
            refusing = (
                [g for g in globs if not g.endswith(NOTE_ONLY_GLOB_SUFFIX) and g not in NOTE_ONLY_GLOBS]
                if globs is not None
                else None
            )
            if field == "command" and isinstance(text, str) and _PLAIN_MESSAGE_RE.fullmatch(text):
                log(home, f"hook PreToolUse: the Mac is away ({exc}); ran a plain gbridge message")
                return
            if field == "command" and isinstance(text, str) and not scripts and not may_need_guard(refusing, text):
                log(home, f"hook PreToolUse: the Mac is away ({exc}); ran a command that matched only note globs")
                return
            what = (
                "this command, which may push or merge,"
                if field == "command"
                else "this Linear issue save"
                if field
                else "this claude.ai publish"
            )
            scope = (
                f"{what} was not run. Commands that cannot push or merge still run"
                if globs
                else "this command was not run: until the guard has answered once, every command needs its check"
            )
            write_denial(
                f"bridge's guard on the Mac could not be reached ({exc}), so {scope}. The tab's ssh tunnel is down "
                "(the Mac may be asleep or offline): retry this once the Mac is back."
                + (PLAIN_MESSAGE_HINT if isinstance(text, str) and "gbridge " in text else "")
            )
            return
        if expired:
            raise GuardDeadline(f"no answer in {GUARD_DEADLINE_S}s")
        if answer.get("checked") is not True:
            why = answer.get("reason") or str(answer.get("stderr") or "").strip() or "no verdict in its answer"
            write_denial(f"bridge's guard on the Mac did not check this command ({why}), so it was not run.")
            return
        save_globs(home, answer.get("globs"))
        save_roots(home, answer.get("roots"))
        save_flag_file(home, ACTIONLINT_ON_FILE, answer.get("actionlint_on_push"))
        save_flag_file(home, SCRIPT_CHECK_ON_FILE, answer.get("host_script_check"))
        output = answer.get("output")
        if isinstance(output, str) and output:
            sys.stdout.write(output)
    except Exception as exc:
        log(home, f"hook PreToolUse: {type(exc).__name__}: {exc}")
        write_denial(f"bridge's guard could not check this command ({type(exc).__name__}: {exc}), so it was not run.")
    finally:
        signal.alarm(0)


def find_worktree_refusal(command: str, cwd: str) -> str | None:
    """Checked on the host, not on the Mac: it reads the host's worktrees."""
    if _OTHER_WORKTREES_RE.search(command):
        return (
            "--ignore-other-worktrees puts two worktrees on one branch: a commit in either leaves the other's files "
            "and index on the old commit, and its next commit undoes yours. Work detached instead: git checkout "
            "--detach <start commit>, commit, then git push origin HEAD:<branch>."
        )
    forced = [m.group(1).strip("'\"") for m in _FORCED_SWITCH_RE.finditer(command)]
    commits = bool(_COMMIT_RE.search(command))
    if not forced and not commits:
        return None
    directories = dict.fromkeys([cwd, *(path for _, path in list_command_dirs(command, cwd))])
    for directory in list(directories)[:GUARD_CHECKOUTS_MAX]:
        for branch in forced:
            holder = find_other_worktree_on(directory, branch)
            if holder:
                return (
                    f"{branch} is checked out in the worktree at {holder}. Taking it here with checkout -B or "
                    "switch -C moves it under that worktree and leaves its files and index on the old commit, so "
                    f"its next commit undoes yours. Work detached instead: git checkout --detach origin/{branch} "
                    f"(or your start commit), commit, then git push origin HEAD:{branch}."
                )
        stale = read_stale_checkout(directory) if commits else None
        if stale:
            branch, old, head = stale
            return (
                f"The worktree at {directory} still has the files and index of {old[:9]}, but its branch {branch} "
                f"has moved on to {head[:9]} from another checkout. git status shows the difference as staged "
                "changes, and a commit now would undo those commits. Catch up first, keeping your own edits: "
                f"git checkout --detach {old[:12]} && git checkout {branch}"
            )
    return None


def list_scripts_to_check(command: str, cwd: str) -> tuple[list[dict[str, str]], str | None]:
    """The shell scripts the command runs whose text the Mac's guard must read, since it sees only the command, and
    why the command is refused here instead: a script this side cannot read or send."""
    scripts: list[dict[str, str]] = []
    problem = collect_scripts_to_check(command, cwd, 0, {}, scripts)
    if problem is None and sum(len(s["text"]) for s in scripts) > GUARD_COMMAND_MAX_CHARS:
        problem = f"runs scripts with over {GUARD_COMMAND_MAX_CHARS} characters of push, merge or close text to check"
    if problem is None:
        return scripts, None
    return [], (
        f"bridge: this command {problem}. The guard cannot check it: run any push, merge or close in it as a plain "
        "command of its own, e.g. `git push origin <branch>` or `gh pr merge <number>`."
    )


def collect_scripts_to_check(
    text: str,
    cwd: str | None,
    depth: int,
    seen_paths: dict[tuple[str, str | None], bool],
    scripts: list[dict[str, str]],
) -> str | None:
    """Reads each shell script the text runs, and the scripts those run, once each; adds to scripts those whose
    text names a push, merge, close or the robot. Returns why the command is refused unread, if it is."""
    # $( ) and backticks inside quotes stay in one word, yet the shell runs them.
    for inner in (
        m[0] or m[1] for m in _SUBSTITUTION_RE.findall(strip_heredoc_bodies(text, keep_stdin_as_script=True) or text)
    ):
        if problem := collect_scripts_to_check(inner, cwd, depth, seen_paths, scripts):
            return problem
    for words, directory in list_commands_with_directory(text, cwd):
        if inner := find_command_string(words):
            if problem := collect_scripts_to_check(inner, directory, depth, seen_paths, scripts):
                return problem
            continue
        found = find_script_path(words, directory)
        # A script run from another directory may run other scripts by relative path, so it is read there again.
        if found is None or (found[0], directory) in seen_paths:
            continue
        path, runs_as_program = found
        script, problem = read_script(path, runs_as_program)
        seen_paths[path, directory] = script is not None
        if sum(seen_paths.values()) > SCRIPT_MAX_COUNT:
            return f"runs more than {SCRIPT_MAX_COUNT} scripts, too many for the guard to read"
        if script is not None and depth == SCRIPT_MAX_DEPTH:
            problem = f"is a script nested more than {SCRIPT_MAX_DEPTH} deep"
        if problem:
            return f"runs {path}, which {problem}"
        if script is None:
            continue
        if _ROBOT in script or may_need_guard(list(_TRIGGER_GLOBS), script):
            scripts.append({"path": path, "text": script})
        if problem := collect_scripts_to_check(script, directory, depth + 1, seen_paths, scripts):
            return f"runs {path}, which {problem}"
    return None


def find_command_string(words: list[str]) -> str | None:
    """The command text that a shell's -c, eval or find -exec runs."""
    head = os.path.basename(words[0])
    if head == "eval":
        return " ".join(words[1:])
    if head == "find":
        starts = [k for k, word in enumerate(words) if word in ("-exec", "-execdir", "-ok", "-okdir")]
        return shlex.join(words[starts[0] + 1 :]) if starts else None
    if head not in _SHELLS:
        return None
    start, flags = read_shell_options(words)
    return words[start] if "c" in flags and start < len(words) else None


def read_shell_options(words: list[str]) -> tuple[int, set[str]]:
    """Where a shell's own options end, and its one-letter flags: with c the next word is command text."""
    i, flags = 1, set[str]()
    while i < len(words) and words[i].startswith(("-", "+")) and words[i] != "--":
        if not words[i].startswith("--"):
            flags |= set(words[i][1:])
        i += 2 if words[i] in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file") else 1
    return i + (words[i : i + 1] == ["--"]), flags


def list_commands_with_directory(text: str, cwd: str | None) -> list[tuple[list[str], str | None]]:
    """Each command's words, its wrappers and assignments dropped, with the directory its literal cd's lead to."""
    text = text.replace("\\\n", "")
    # Unclear heredocs are read as commands: a wrong guess only sends a script the Mac then passes.
    text = strip_heredoc_bodies(text, keep_stdin_as_script=True) or text
    try:
        words = lex_shell_words(text)
    except ValueError:
        # One open quote should not hide the rest: read line by line, an unreadable line split on spaces.
        words: list[str] = []
        for line in text.splitlines():
            try:
                words += [*lex_shell_words(line), "\n"]
            except ValueError:
                words += [*line.split(), "\n"]
    commands: list[tuple[list[str], str | None]] = []
    current: list[str] = []
    directory = cwd
    # The outer command's words so far, its directory, and whether the words inside the parentheses run.
    outer_commands: list[tuple[list[str], str | None, bool]] = []

    # Shell variables set to a plain value earlier in the text, as in S=/tmp/x; bash $S/push.sh.
    variables: dict[str, str] = {}

    def end_command() -> None:
        nonlocal current, directory
        current = [_VARIABLE_RE.sub(lambda m: variables.get(m[1] or m[2], m[0]), word) for word in current]
        assignments = current[1:] if current[:1] == ["export"] else current
        if assignments and all(_ENV_ASSIGNMENT_RE.match(word) for word in assignments):
            for name, _, value in (word.partition("=") for word in assignments):
                variables[name] = value
        env_directory = (
            next((value for option, value in pairwise(current) if option in ("-C", "--chdir")), None)
            if current[:1] == ["env"]
            else None
        )
        current = strip_prefixes(current)
        if env_directory is not None and current:
            commands.append((current, resolve_cd(directory, env_directory)))
        elif current[:1] in (["cd"], ["pushd"]):
            targets = [word for word in current[1:] if word == "-" or not word.startswith("-")]
            directory = resolve_cd(directory, targets[0] if targets else "~")
        elif current[:1] == ["popd"]:
            directory = None
        elif current:
            commands.append((current, directory))
        current = []

    for word in [*words, "\n"]:
        if word.endswith(("<(", ">(")):
            outer_commands.append(([*current, word], directory, True))
            current = []
        elif not word or word.strip("();|&\n"):
            if current or word not in _COMMAND_START_KEYWORDS:
                current.append(word)
        else:
            for mark in word:
                if mark == "(" and (not current or current[-1].endswith(("$", "="))):
                    # (...) and $(...) run commands, and their cd ends at the ")"; NAME=(...) is an array of words.
                    outer_commands.append((current, directory, not current or current[-1].endswith("$")))
                    current = []
                elif mark == ")" and outer_commands:
                    if outer_commands[-1][2]:
                        end_command()
                    current, directory, _ = outer_commands.pop()
                else:
                    end_command()
    return commands


def lex_shell_words(text: str) -> list[str]:
    # A comment's end swallows its line break, so each break is doubled to keep the next command apart.
    lexer = shlex.shlex(text.replace("\n", "\n\n"), posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return list(lexer)


def strip_prefixes(words: list[str]) -> list[str]:
    i = 0
    while i < len(words):
        word = words[i]
        if _ENV_ASSIGNMENT_RE.match(word):
            i += 1
            continue
        word = os.path.basename(word)
        if word not in _WRAPPER_VALUE_OPTIONS:
            break
        if word == "command" and words[i + 1 : i + 2] in (["-v"], ["-V"]):
            return []
        i += 1
        while i < len(words) and words[i].startswith("-"):
            i += 2 if words[i] in _WRAPPER_VALUE_OPTIONS[word] else 1
        if word in ("timeout", "gtimeout"):
            i += 1
    return words[i:]


def resolve_cd(directory: str | None, target: str) -> str | None:
    if any(c in target for c in "$`*?[") or target == "-":
        return None
    if target == "~" or target.startswith("~/"):
        return os.path.expanduser(target)
    if directory is None and not target.startswith("/"):
        return None
    return os.path.normpath(os.path.join(directory or "/", target))


def find_script_path(words: list[str], directory: str | None) -> tuple[str, bool] | None:
    """The path of the shell script a command runs, and whether it runs as a program (then its #! line decides)."""
    head = os.path.basename(words[0])
    path, runs_as_program = None, False
    if head in ("source", ".") and len(words) > 1:
        path = words[1]
    elif head in _SHELLS:
        i, flags = read_shell_options(words)
        if {"c", "n"} & flags:
            return None
        if "s" not in flags and i < len(words) and not words[i].startswith(("<", ">")):
            path = words[i]
        elif "<" in words[i:-1]:
            path = words[words.index("<", i) + 1]
    elif "/" in words[0]:
        path, runs_as_program = words[0], True
    if path is None or any(c in path for c in "$`*?["):
        return None
    if path.startswith("~/"):
        path = os.path.expanduser(path)
    elif not path.startswith("/"):
        if directory is None:
            return None
        # Not normalized: past a symlink, a .. leads where the kernel takes it.
        path = os.path.join(directory, path.removeprefix("./"))
    return path, runs_as_program


def read_script(path: str, runs_as_program: bool) -> tuple[str | None, str | None]:
    """(its text, None); (None, why it is refused); (None, None) for what the shell would not run as a shell script."""
    try:
        mode = os.stat(path).st_mode
        if stat.S_ISFIFO(mode):
            # Reading it would hang the hook, and the shell could still run what it is sent.
            return None, "is a fifo, which the guard cannot read"
        if not stat.S_ISREG(mode) or (runs_as_program and not os.access(path, os.X_OK)):
            return None, None
        with open(path, "rb") as f:
            head = f.read(4096)
            if b"\0" in head:
                return None, None
            if runs_as_program and head.startswith(b"#!"):
                names = [os.path.basename(w) for w in head[2:].split(b"\n", 1)[0].decode(errors="replace").split()]
                if names[:1] == ["env"]:
                    names = [name for name in names[1:] if not name.startswith("-")]
                program = names[0] if names else ""
                if program not in _SHELLS:
                    return None, None
            data = head + f.read(SCRIPT_MAX_BYTES + 1 - len(head))
    except OSError:
        # Missing or unreadable: the shell cannot run it either.
        return None, None
    if len(data) > SCRIPT_MAX_BYTES:
        return None, f"is over {SCRIPT_MAX_BYTES} bytes, too long for the guard to read"
    return data.decode(errors="replace"), None


def find_other_worktree_on(directory: str, branch: str) -> str | None:
    listing = run_local_git(directory, "worktree", "list", "--porcelain")
    top = run_local_git(directory, "rev-parse", "--show-toplevel")
    if listing is None or top is None or listing.returncode or top.returncode:
        return None
    own = os.path.realpath(top.stdout.strip())
    path = None
    for line in listing.stdout.splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}" and path and os.path.realpath(path) != own:
            return path
    return None


def read_stale_checkout(directory: str) -> tuple[str, str, str] | None:
    """(branch, the commit this worktree last checked out, the branch's head) when another checkout moved the branch
    and this worktree's index still differs from it. A worktree moves its own HEAD reflog with every switch, commit
    or reset; another worktree's commits on the branch log only the branch's reflog."""
    branch = run_local_git(directory, "symbolic-ref", "-q", "--short", "HEAD")
    git_dir = run_local_git(directory, "rev-parse", "--absolute-git-dir")
    head = run_local_git(directory, "rev-parse", "-q", "--verify", "HEAD")
    if not branch or not git_dir or not head or branch.returncode or git_dir.returncode or head.returncode:
        return None
    try:
        last = (Path(git_dir.stdout.strip()) / "logs" / "HEAD").read_text().splitlines()[-1].split()[1]
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    if last == head.stdout.strip():
        return None
    staged = run_local_git(directory, "diff-index", "--cached", "--quiet", "HEAD")
    if staged is None or staged.returncode != 1:
        return None
    return branch.stdout.strip(), last, head.stdout.strip()


def run_local_git(directory: str, *args: str) -> subprocess.CompletedProcess[str] | None:
    """A git that cannot run here leaves the command to git itself."""
    try:
        return subprocess.run(
            ["git", "-C", directory, *args],
            capture_output=True,
            text=True,
            timeout=LOCAL_GIT_TIMEOUT_S,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None


def read_globs(home: Path) -> list[str] | None:
    try:
        raw: Any = json.loads((home / GLOBS_FILE).read_text())
    except (OSError, ValueError):
        return None
    return [str(g) for g in cast(list[Any], raw)] if isinstance(raw, list) and raw else None


NOTE_ONLY_GLOB_SUFFIX = "|*"
NOTE_ONLY_GLOBS = ("*|*$[?]*", "*|*${?}*")
"""The Mac's globs for a piped checker, and for a pipe with a later $?, which only ever get a note added
(install.list_guard_globs)."""


def may_need_guard(globs: list[str] | None, command: str) -> bool:
    """The Mac's own gate: its shell guard starts only for a command matching one of its globs; unknown globs pass
    every command to it. Quotes and line continuations are dropped too, since the shell runs git pu""sh as git push."""
    if globs is None:
        return True
    plain = _QUOTING_RE.sub("", command.replace("\\\n", ""))
    return any(fnmatch.fnmatchcase(text, glob) for glob in globs for text in (command, plain))


def save_globs(home: Path, globs: object) -> None:
    save_strings(home, GLOBS_FILE, globs)


def save_roots(home: Path, roots: object) -> None:
    save_strings(home, ROOTS_FILE, roots)


def save_strings(home: Path, name: str, values: object) -> None:
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in cast(list[Any], values)):
        return
    text = json.dumps(values)
    with contextlib.suppress(OSError):
        if (home / name).read_text() == text:
            return
    tmp = home / f".{name}.{os.getpid()}"
    tmp.write_text(text)
    tmp.replace(home / name)


def read_roots(home: Path) -> list[str] | None:
    try:
        raw: Any = json.loads((home / ROOTS_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, list):
        return None
    return [str(r) for r in cast(list[Any], raw) if isinstance(r, str) and os.path.isabs(r)] or None


def read_guard_checkouts(
    home: Path, command: str, cwd: str, expired: Callable[[], bool] = lambda: False
) -> list[dict[str, Any]]:
    """The git facts of each checkout the command may run in, if its real path is under a root the Mac named.

    The Mac reads a push only in a directory reported here; what is left out is unreadable there and refused.
    """
    roots = read_roots(home)
    real_roots = [os.path.realpath(r) for r in roots] if roots else []
    routes: dict[str, list[str]] = {}
    for directory, route in [(cwd, cwd), *list_command_dirs(command, cwd)]:
        routes.setdefault(directory, []).append(route)
    found: list[dict[str, Any]] = []
    for directory, ways in list(routes.items())[:GUARD_CHECKOUTS_MAX]:
        real_dir = os.path.realpath(directory)
        # The Mac knows the directory only by name; every way the command reaches it must be that same place.
        if not all(os.path.isdir(way) and os.path.realpath(way) == real_dir for way in ways):
            continue
        try:
            facts = read_guard_git_info(directory)
            # A read may have swallowed the alarm; the next one must not run past the deadline too.
            if expired():
                raise GuardDeadline(f"no answer in {GUARD_DEADLINE_S}s")
            # git finds the repo from the physical directory; a symlink on the way may lead it to another one.
            physical = read_guard_git_info(real_dir)
            if expired():
                raise GuardDeadline(f"no answer in {GUARD_DEADLINE_S}s")
        except (OSError, UnicodeDecodeError):
            continue
        if facts is None or physical is None:
            continue
        real_root = os.path.realpath(facts["repo_root"])
        if os.path.realpath(physical["repo_root"]) != real_root:
            continue
        # Without the Mac's roots yet only cwd, Claude's own working directory, is reported, as before roots existed.
        inside = any(is_within(real_root, r) for r in real_roots)
        if inside or (roots is None and directory == cwd):
            entry = {**facts, "dir": directory, "real_root": real_root}
            if facts["branch"] and _PUSH_RE.search(command):
                entry["empty_diffs"] = read_empty_diffs(directory, facts["branch"])
                if lint := read_workflow_lint(home, directory, facts["branch"]):
                    entry["workflow_lint"] = lint
            # As may_need_guard reads it: the shell runs gh pr cr""eate as gh pr create.
            plain = _QUOTING_RE.sub("", command.replace("\\\n", ""))
            changed = read_changed_files(directory, read_pr_base(plain)) if PR_CREATE_RE.search(plain) else None
            if changed is not None:
                entry["changed_files"] = changed
            found.append(entry)
    return found


UNREADABLE_DIFF = "?unreadable"
"""Sent in place of the diffs when git fails, so the Mac refuses the push rather than letting an empty file through."""


def read_empty_diffs(directory: str, branch: str) -> list[str]:
    """Per remote commit the branch builds on, its raw diff to the branch cut to the empty files added or deleted;
    UNREADABLE_DIFF alone if git fails."""
    listed = run_local_git(directory, "rev-list", "--boundary", branch, "--not", "--remotes")
    if listed is None or listed.returncode != 0:
        return [UNREADABLE_DIFF]
    if not listed.stdout:
        return []
    bases = [line[1:] for line in listed.stdout.splitlines() if line.startswith("-")] or [EMPTY_TREE]
    diffs: list[str] = []
    for base in bases:
        done = run_local_git(
            directory, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--diff-filter=AD", base, branch
        )
        if done is None or done.returncode != 0:
            return [UNREADABLE_DIFF]
        fields = done.stdout.split("\0")
        kept: list[str] = []
        for meta, path in zip(fields[::2], fields[1::2], strict=False):
            parts = meta.split()
            if len(parts) >= 5 and (
                (parts[4] == "A" and parts[3] == EMPTY_BLOB) or (parts[4] == "D" and parts[2] == EMPTY_BLOB)
            ):
                kept.append(f"{meta}\0{path}\0")
        diffs.append("".join(kept))
    return diffs


def read_workflow_lint(home: Path, directory: str, branch: str) -> str:
    """bridge.workflow_lint on this host: actionlint's findings on the workflow files the branch changes that its base
    revisions do not have; "" when the Mac's key is off, none changed, actionlint is missing, slow or finds none new."""
    import tarfile

    if not (home / ACTIONLINT_ON_FILE).exists():
        return ""
    listed = run_local_git(directory, "rev-list", "--boundary", branch, "--not", "--remotes")
    if listed is None or listed.returncode != 0 or not listed.stdout:
        return ""
    bases = [line[1:] for line in listed.stdout.splitlines() if line.startswith("-")] or [EMPTY_TREE]
    changed: set[str] | None = None
    for base in bases:
        done = run_local_git(
            directory, "diff", "--name-only", "-z", "--no-renames", "--no-relative", "--diff-filter=AM", base, branch
        )
        if done is None or done.returncode != 0:
            return ""
        paths = {
            p
            for p in done.stdout.split("\0")
            if os.path.dirname(p) == ".github/workflows" and p.endswith((".yml", ".yaml"))
        }
        changed = paths if changed is None else changed & paths
    if not changed or shutil.which("actionlint") is None:
        return ""
    top = run_local_git(directory, "rev-parse", "--show-toplevel")
    if top is None or top.returncode != 0:
        return ""
    try:
        with tempfile.TemporaryDirectory() as scratch:
            deadline = time.monotonic() + LINT_TIMEOUT_S
            pushed_findings = lint_tree(
                top.stdout.strip(), branch, sorted(changed), os.path.join(scratch, "pushed"), deadline
            )
            if isinstance(pushed_findings, str):
                return "\n".join(pushed_findings.splitlines()[:8])
            if not pushed_findings:
                return ""
            base_runs = [
                lint_tree(top.stdout.strip(), base, sorted(changed), os.path.join(scratch, f"base{i}"), deadline)
                for i, base in enumerate(bases)
            ]
    except subprocess.TimeoutExpired:
        log(home, f"actionlint took over {LINT_TIMEOUT_S}s, so the push's workflow files were not checked")
        return ""
    except (OSError, subprocess.SubprocessError, tarfile.TarError):
        return ""
    new_errors, old_count = map_findings_to_new_errors(
        pushed_findings, [run for run in base_runs if isinstance(run, list)]
    )
    if old_count:
        log(home, f"actionlint findings the push's base already has, not refused: {old_count}")
    return "\n".join(new_errors[:8])


def lint_tree(
    top: str, tree: str, paths: list[str], folder: str, deadline: float
) -> list[dict[str, object]] | str | None:
    """bridge.workflow_lint's copy: actionlint's findings on those of the paths the tree has, run in its .github
    folder beside an empty .git; actionlint's error when it fails, None without .github."""
    import tarfile

    archive = subprocess.run(
        ["git", "-C", top, "archive", tree, ".github"],
        capture_output=True,
        timeout=max(deadline - time.monotonic(), 0.01),
    )
    if archive.returncode != 0:
        return None
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(folder, filter="data")
    os.mkdir(os.path.join(folder, ".git"))
    present = [path for path in paths if os.path.isfile(os.path.join(folder, path))]
    if not present:
        return []
    done = subprocess.run(
        ["actionlint", "-format", "{{json .}}", *present], cwd=folder, capture_output=True, text=True,
        timeout=max(deadline - time.monotonic(), 0.01),
    )  # fmt: skip
    if done.returncode == 0:
        return []
    try:
        return json.loads(done.stdout)
    except ValueError:
        return done.stderr.strip() or f"actionlint failed with exit code {done.returncode}"


def map_findings_to_new_errors(
    pushed_findings: list[dict[str, object]], base_runs: list[list[dict[str, object]]]
) -> tuple[list[str], int]:
    """bridge.workflow_lint's copy: the pushed findings that no base has as many of, compared without line numbers;
    also how many pushed findings a base already had."""

    def map_finding_to_key(finding: dict[str, object]) -> tuple[str, str, str]:
        # Line numbers in shellcheck's, pyflakes' and actionlint's messages, and the scratch folder's path.
        message = re.sub(
            r"\b\d+:\d+:|\b(?:line|col|column):?\s*\d+|\S*/(?:pushed|base\d+)/", ":", str(finding["message"])
        )
        return str(finding["filepath"]), str(finding["kind"]), message

    base_counts: Counter[tuple[str, str, str]] = Counter()
    for run in base_runs:
        base_counts |= Counter(map(map_finding_to_key, run))
    new_errors: list[str] = []
    old_count = 0
    for finding in pushed_findings:
        key = map_finding_to_key(finding)
        if base_counts[key] > 0:
            base_counts[key] -= 1
            old_count += 1
        else:
            new_errors.append(f"{key[0]}:{finding['line']}:{finding['column']}: {finding['message']} [{key[1]}]")
    return new_errors, old_count


def save_flag_file(home: Path, file_name: str, on: object) -> None:
    """A Mac key such as actionlint_on_push, kept from its last answer as a file present only while the key is on."""
    if on is True:
        (home / file_name).touch()
    elif on is False:
        (home / file_name).unlink(missing_ok=True)


def read_pr_base(command: str) -> str:
    """The --base a gh pr create names, or "" for the default branch."""
    found = _PR_BASE_RE.findall(command)
    return found[-1] if found else ""


def read_changed_files(directory: str, base: str = "") -> list[str] | None:
    """The files a PR from this checkout would change since its base (the default branch when empty): its commits,
    and the index and working tree for a commit earlier in the same command; a revert left uncommitted hides no
    committed file."""
    for ref in (f"origin/{base}",) if base else ("origin/HEAD", "origin/main", "origin/master"):
        found: set[str] = set()
        for span in (["--merge-base", ref], ["--cached", "--merge-base", ref], [f"{ref}...HEAD"]):
            done = run_local_git(directory, "diff", "--name-only", "-z", "--no-renames", "--no-relative", *span, "--")
            if done is None or done.returncode != 0:
                break
            found.update(name for name in done.stdout.split("\0") if name)
        else:
            return sorted(found)
    return None


def read_real_roots(home: Path) -> dict[str, str]:
    """The Mac compares real paths with these: it cannot resolve a symlinked root itself."""
    return {r: os.path.realpath(r) for r in read_roots(home) or []}


def is_within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def strip_heredoc_bodies(command: str, keep_stdin_as_script: bool = False) -> str | None:
    """The command with each heredoc's body lines left out; None when a body has no end line, or when a << or a
    quote stands where this small reader cannot tell what the shell makes of it. Lines hidden wrongly could hide a cd,
    so a << inside quotes is no heredoc, and anything unclear gives None: no directory, and the Mac refuses.
    keep_stdin_as_script keeps the body of a heredoc fed to a shell, which runs it as its script."""
    kept: list[str] = []
    pending: list[tuple[str, bool]] = []
    # Open quotes and substitutions: ' and " quote; $( and ` start unquoted text again, even inside "...".
    stack: list[str] = []
    for line in command.split("\n"):
        if pending:
            delimiter, tabs = pending[0]
            if (line.lstrip("\t") if tabs else line) == delimiter:
                pending.pop(0)
            continue
        kept.append(line)
        starts = _find_heredoc_starts(line, stack)
        if starts is None or len(starts) != len(_REDIRECT_RE.findall(line)):
            return None
        for at in starts:
            match = _HEREDOC_RE.match(line, at)
            if match is None:
                return None
            if keep_stdin_as_script and any(os.path.basename(word) in _SHELLS for word in line[:at].split()):
                continue
            pending.append((match.group(2) or match.group(3) or match.group(4), match.group(1) == "-"))
    return None if pending or stack else "\n".join(kept)


def _find_heredoc_starts(line: str, stack: list[str]) -> list[int] | None:
    """Where an unquoted << starts on the line; stack carries the open quotes over to the next line. None for
    $'...', arithmetic and a backtick inside double quotes, which this reader does not follow."""
    starts: list[int] = []
    i = 0
    while i < len(line):
        top = stack[-1] if stack else ""
        c = line[i]
        if top == "'":
            if c == "'":
                stack.pop()
        elif c == "\\":
            i += 1
        elif top == '"':
            if c == '"':
                stack.pop()
            elif line.startswith("$((", i) or c == "`":
                return None
            elif line.startswith("$(", i):
                stack.append("$(")
                i += 1
        elif line.startswith(("$'", "$((", "(("), i):
            return None
        elif c in "'\"":
            stack.append(c)
        elif line.startswith("$(", i):
            stack.append("$(")
            i += 1
        elif c == "`":
            stack.pop() if top == "`" else stack.append("`")
        elif c == "(" and top in ("$(", "("):
            stack.append("(")
        elif c == ")" and top in ("$(", "("):
            stack.pop()
        elif c == "#" and (i == 0 or line[i - 1] in " \t;&|()"):
            break
        elif c == "<":
            run = len(line) - i - len(line[i:].lstrip("<"))
            if run == 2:
                starts.append(i)
            i += run
            continue
        i += 1
    return starts


def list_command_dirs(command: str, cwd: str) -> list[tuple[str, str]]:
    """Where its cd and git -C words lead: the name the Mac's guard gives each, and the path the shell or git takes
    there. A word read wrongly costs nothing: the Mac never looks it up, or finds no checkout there and refuses."""
    # A heredoc's body is data to the shell, yet would read here as commands.
    stripped = strip_heredoc_bodies(command)
    if stripped is None:
        return []
    lexer = shlex.shlex(stripped.replace("\\\n", ""), posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return []
    quoted_tilde = bool(_QUOTED_TILDE_RE.search(command))
    found: list[tuple[str, str]] = []
    current: tuple[str, str] | None = (cwd, cwd)

    def resolve(base: tuple[str, str] | None, target: str, tilde: bool = True) -> tuple[str, str] | None:
        """(the guard's name for it, the path the kernel takes) from base, the same pair; None if unreadable."""
        if target.startswith("-") or any(c in target for c in "$`;&|()<>"):
            return None
        if base is None and not target.startswith(("/", "~")):
            return None
        parts = target.split("/")
        while parts and parts[0] == "..":
            parts.pop(0)
        if ".." in parts:
            # git takes a .. after a symlink physically; the Mac refuses such a path anyway.
            return None
        if target.startswith("~"):
            # The shell expands only an unquoted ~ that starts a word: not -C~/x, '~/x' or ~""/x.
            if not tilde or quoted_tilde or not (target == "~" or target.startswith("~/")):
                return None
            target = os.path.expanduser("~") + target[1:]
        name, route = base or ("/", "/")
        return os.path.normpath(os.path.join(name, target)), os.path.join(route, target)

    i = 0
    while i < len(words) - 1:
        word = words[i]
        # Only a command's own name: `echo cd x` changes no directory.
        at_start = i == 0 or not words[i - 1].strip("();|&\n")
        if not at_start:
            i += 1
            continue
        if word == "cd":
            step = resolve(current, words[i + 1])
            if step:
                found.append(step)
            # The shell's cd is logical: from there on it stands in the directory its name resolves to.
            current = (step[0], step[0]) if step else None
            i += 2
            continue
        if word == "git":
            # git -C is physical: each next -C goes on from where the last one led.
            place = current
            i += 1
            while i < len(words) and words[i].startswith("-"):
                arg = words[i]
                if arg == "-C" and i + 1 < len(words):
                    step = resolve(place, words[i + 1])
                    i += 2
                elif arg.startswith("-C") and len(arg) > 2:
                    step = resolve(place, arg[2:], tilde=False)
                    i += 1
                else:
                    i += 1
                    continue
                if step:
                    found.append(step)
                place = step
            continue
        i += 1
    return found


def write_denial(reason: str) -> None:
    decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
    sys.stdout.write(json.dumps({"hookSpecificOutput": decision}))


def run_hook(home: Path, event: str) -> None:
    """Fails open: a hook must never stop the session, whatever happens to the tunnel. The sandbox logins are hidden
    here, not on the Mac: the Mac never gets the tool result, and it may be asleep."""
    output = ""
    payload: dict[str, Any] = {}
    try:
        raw: Any = json.loads(sys.stdin.read() or "{}")
        payload = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
        if not (event in GATED_EVENTS and time.time() < read_hint(home)):
            output = send_hook(home, event, payload)
    except Exception as exc:
        log(home, f"hook {event}: {type(exc).__name__}: {exc}")
    if event == "PostToolUse":
        try:
            output = hide_sandbox_logins(payload, output, lambda context, detail: log(home, f"{context}: {detail}"))
        except Exception as exc:
            log(home, f"hook {event}: hiding sandbox logins failed: {type(exc).__name__}: {exc}")
    if output:
        sys.stdout.write(output)


def find_safety_stop_at(transcript_path: str) -> int | None:
    """When a safety classifier stopped the main thread's answer, if nothing was said since: only Claude Code's own
    retry line sets refusalRetry, so a transcript that quotes its text does not count. Run by the Mac's hooks too."""
    try:
        with open(transcript_path, "rb") as f:
            start = max(0, f.seek(0, os.SEEK_END) - SAFETY_STOP_TAIL_MAX)
            f.seek(start)
            lines = f.read().split(b"\n")
    except OSError:
        return None
    for raw in reversed(lines[1:] if start else lines):
        try:
            entry: Any = json.loads(raw)
        except ValueError:
            continue
        data = cast(dict[str, Any], entry) if isinstance(entry, dict) else {}
        if data.get("type") not in ("user", "assistant") or data.get("isSidechain"):
            continue
        if data["type"] != "user" or data.get("refusalRetry") is not True:
            return None
        try:
            # A host may run a Python before 3.11, whose fromisoformat takes no "Z".
            return int(datetime.fromisoformat(str(data.get("timestamp")).replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return None


def send_hook(home: Path, event: str, payload: dict[str, Any]) -> str:
    """The Mac's reply to the hook: its output, or "" when it has none."""
    trimmed = {k: v for k, v in payload.items() if k in HOOK_FIELDS}
    for key in ("prompt", "last_assistant_message"):
        if isinstance(trimmed.get(key), str):
            trimmed[key] = trimmed[key][:TEXT_MAX_CHARS]
    transcript_path = payload.get("transcript_path")
    # The Mac cannot read this host's transcripts, and a dialog is all that fires when the classifier stops a turn.
    if event == "Notification" and isinstance(transcript_path, str):
        trimmed["safety_stop_at"] = find_safety_stop_at(transcript_path)
    cwd = trimmed.get("cwd")
    git = read_git_info(cwd) if isinstance(cwd, str) else None
    body = {"event": event, "payload": trimmed, "git": git}
    try:
        answer = post(home, "/hook", body, HOOK_TIMEOUT_S)
    except OSError:
        if event in REPLAYED_EVENTS:
            keep_for_replay(home, body)
        raise
    # Whatever this hook says is newer than a state still waiting to be replayed.
    (home / PENDING_FILE).unlink(missing_ok=True)
    save_globs(home, answer.get("globs"))
    save_roots(home, answer.get("roots"))
    save_flag_file(home, ACTIONLINT_ON_FILE, answer.get("actionlint_on_push"))
    save_flag_file(home, SCRIPT_CHECK_ON_FILE, answer.get("host_script_check"))
    due = answer.get("hint_due")
    if isinstance(due, int):
        write_hint(home, due)
    output = answer.get("output")
    return output if isinstance(output, str) else ""


SANDBOX_LOGINS_HIDDEN = (
    "<!-- sandbox-logins: hidden by bridge; to use them in a script, without printing them: "
    "sandbox-logins-env.sh <owner/repo> <PR> <file>, then: set -a; . <file>; set +a. "
    "A person opens the PR's sandbox card on the dashboard -->"
)
_LT = r"(?:<|\\u003c)"
_GT = r"(?:>|\\u003e)"
# The \u003c form is how Go's JSON encoder (gh --json) writes "<".
_LOGINS_OPEN = rf"{_LT}!--\s*sandbox-logins\s*--{_GT}"
_LOGINS_CLOSE = rf"{_LT}!--\s*/sandbox-logins\s*--{_GT}"
_SANDBOX_LOGINS_BLOCK_RE = re.compile(rf"{_LOGINS_OPEN}.*?(?:{_LOGINS_CLOSE}|\Z)", re.S | re.I)
_LOGINS_CLOSE_RE = re.compile(_LOGINS_CLOSE, re.I)
_SANDBOX_LOGINS_MARKER_RE = re.compile(rf"{_LOGINS_OPEN}|{_LOGINS_CLOSE}", re.I)
_STREAMS = ("stdout", "stderr")


CODEX_HIDDEN_OUTPUT_HEADER = "bridge: the command ran; its output follows with the sandbox logins hidden.\n"
CODEX_UNCHECKED_OUTPUT_HEADER = (
    "bridge: the command ran; its output was too long to check for sandbox logins, so only the part bridge saw "
    "follows. Narrow the command (gh --json with --jq, head, grep) to read the rest.\n"
)
CODEX_WITHHELD_OUTPUT = (
    "bridge: the command ran; its output is withheld: it was cut, and sandbox logins may be in it. "
    "Rerun with the output filtered (gh --json with --jq, grep), or written to a file you grep."
)
_CODEX_TRUNCATED_OUTPUT_RE = re.compile(r"\AWarning: truncated output \(original token count: \d+\)")
_GITHUB_COMMAND_RE = re.compile(r"\bgh\b|github", re.I)


def _hide_logins_blocks(text: str) -> str:
    hidden = _SANDBOX_LOGINS_BLOCK_RE.sub(SANDBOX_LOGINS_HIDDEN, text)
    # A closing marker left now has lost its opening one.
    lone_closes = list(_LOGINS_CLOSE_RE.finditer(hidden))
    return SANDBOX_LOGINS_HIDDEN + hidden[lone_closes[-1].end() :] if lone_closes else hidden


def hide_sandbox_logins(payload: dict[str, object], output: str, log_error: Callable[[str, str], None]) -> str:
    """A PR's sandbox comment wraps the test logins in sandbox-logins markers; a Bash result that reads it must not
    put their passwords into the agent's context. A block without its closing marker is hidden to the end, one
    without its opening marker from the start. The replacement joins the reply already built (additionalContext) in
    one JSON object."""
    response = payload.get("tool_response")
    if payload.get("tool_name") != "Bash":
        return output
    if isinstance(response, str):
        tool_input = payload.get("tool_input")
        command = str(cast(dict[str, object], tool_input).get("command")) if isinstance(tool_input, dict) else ""
        return _hide_sandbox_logins_from_codex(response, command, output, log_error)
    if not isinstance(response, dict):
        return output
    fields = cast(dict[str, object], response)
    if not any("sandbox-logins" in str(fields.get(key)) for key in _STREAMS):
        return output
    hidden = dict(fields)
    for key in _STREAMS:
        if isinstance(hidden.get(key), str):
            hidden[key] = _hide_logins_blocks(cast(str, hidden[key]))
    return _merge_into_post_tool_use_reply(output, {"updatedToolOutput": hidden}, {}, log_error)


def _hide_sandbox_logins_from_codex(
    response: str, command: str, output: str, log_error: Callable[[str, str], None]
) -> str:
    """Codex sends the command's output as one string and ignores updatedToolOutput; a block decision replaces the
    output its model sees with the reason, shown as a failed script, so the reason says the command did run.
    A long output reaches the hook cut to its head and tail while the model's script gets all of it. A cut can drop
    one marker and keep the logins next to the other, so a cut output showing either marker is withheld whole. A cut
    output of a GitHub command with no marker in sight may hold the logins in its middle: only head and tail go on."""
    if _CODEX_TRUNCATED_OUTPUT_RE.match(response):
        if _SANDBOX_LOGINS_MARKER_RE.search(response):
            reason = CODEX_WITHHELD_OUTPUT
        elif _GITHUB_COMMAND_RE.search(command):
            reason = CODEX_UNCHECKED_OUTPUT_HEADER + response
        else:
            return output
    else:
        hidden = _hide_logins_blocks(response) if "sandbox-logins" in response else response
        if hidden == response:
            return output
        reason = CODEX_HIDDEN_OUTPUT_HEADER + hidden
    return _merge_into_post_tool_use_reply(output, {}, {"decision": "block", "reason": reason}, log_error)


def _merge_into_post_tool_use_reply(
    output: str,
    hook_specific_fields: dict[str, object],
    reply_fields: dict[str, object],
    log_error: Callable[[str, str], None],
) -> str:
    reply: dict[str, object] = {}
    specific: dict[str, object] = {}
    try:
        if output:
            reply = cast(dict[str, object], json.loads(output))
            specific = cast(dict[str, object], reply.get("hookSpecificOutput") or {})
    except (ValueError, AttributeError):
        log_error("hook PostToolUse", "sandbox logins hidden; the hook's own reply was not JSON and was dropped")
        reply, specific = {}, {}
    specific.update({"hookEventName": "PostToolUse", **hook_specific_fields})
    reply["hookSpecificOutput"] = specific
    reply.update(reply_fields)
    return json.dumps(reply)


def keep_for_replay(home: Path, body: dict[str, Any]) -> None:
    """A lost Stop would leave the worker shown at work for good; the replayer sends it once the Mac is back."""
    tmp = home / f".{PENDING_FILE}.{os.getpid()}"
    tmp.write_text(json.dumps({**body, "at_ns": time.time_ns()}))
    tmp.replace(home / PENDING_FILE)
    start_replay(home)


def start_replay(home: Path) -> None:
    """A process of its own, so delivery needs no further call from the worker."""
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "_replay"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env={**os.environ, "GBRIDGE_DIR": str(home)},
    )


def replay_pending(home: Path) -> None:
    """One replayer at a time; it ends once no saved message waits and the state is sent, superseded, or too old
    to matter. A saved message waits as long as it has to."""
    with (home / "replay.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        deadline = time.monotonic() + REPLAY_FOR_S
        while True:
            flush_saved_messages(home)
            state_waits = time.monotonic() < deadline and not send_pending_state(home)
            if not state_waits and not list_saved_messages(home):
                return
            time.sleep(REPLAY_EVERY_S)


def send_pending_state(home: Path) -> bool:
    """False while a state still waits for the Mac."""
    try:
        text = (home / PENDING_FILE).read_text()
    except OSError:
        return True
    body = json.loads(text)
    age_ns = time.time_ns() - int(body.pop("at_ns", time.time_ns()))
    try:
        post(home, "/hook", {**body, "age_ns": age_ns}, HOOK_TIMEOUT_S)
    except OSError:
        return False
    with contextlib.suppress(OSError):
        if (home / PENDING_FILE).read_text() == text:
            (home / PENDING_FILE).unlink()
    return True


def post(home: Path, path: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
    import urllib.error
    import urllib.request

    port = (home / "port").read_text().strip()
    if not port.isdigit():
        raise OSError("no tunnel port yet")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {(home / 'token').read_text().strip()}",
            "X-Bridge-Worker": (home / "worker").read_text().strip(),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw: Any = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return {"stdout": "", "stderr": f"gbridge: bridge refused ({exc.code}): {detail}\n", "code": 2,
                "http_status": exc.code}  # fmt: skip
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else {}


def read_hint(home: Path) -> float:
    try:
        return float((home / "hint").read_text().strip() or 0)
    except (OSError, ValueError):
        return 0.0


def write_hint(home: Path, due: int) -> None:
    tmp = home / f".hint.{os.getpid()}"
    tmp.write_text(f"{due}\n")
    tmp.replace(home / "hint")


def log(home: Path, line: str) -> None:
    try:
        with (home / "gbridge.log").open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def read_guard_git_info(cwd: str) -> dict[str, Any] | None:
    """None when the environment picks another repo or config than the checkout's own: the guard then reads no
    target from this checkout's facts."""
    if any(_REPO_ENV_RE.match(name) for name in os.environ):
        return None
    return read_git_info(cwd)


def read_git_info(cwd: str) -> dict[str, Any] | None:
    """From files, as on the Mac: the dashboard shows the repo and branch, and the guard reads remotes and push
    settings. Only those facts leave the host, never the config text: remote URLs can carry credentials."""
    for directory in (Path(cwd), *Path(cwd).parents):
        dot_git = directory / ".git"
        git_dir: Path | None = None
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            content = dot_git.read_text().strip()
            if content.startswith("gitdir:"):
                found = Path(content.removeprefix("gitdir:").strip())
                git_dir = found if found.is_absolute() else (directory / found).resolve()
        if git_dir is not None:
            return {"repo_root": str(directory), "branch": read_branch(git_dir), **read_config_facts(git_dir)}
    return None


def read_branch(git_dir: Path) -> str | None:
    try:
        head = (git_dir / "HEAD").read_text().strip()
    except OSError:
        return None
    if head.startswith("ref: refs/heads/"):
        return head.removeprefix("ref: refs/heads/")
    return head[:12] or None


def read_config_facts(git_dir: Path) -> dict[str, Any]:
    """Parsed as bridge.gitinfo.map_git_config_to_facts parses on the Mac; the two must agree."""
    common = git_dir
    if (git_dir / "commondir").is_file():
        common = (git_dir / (git_dir / "commondir").read_text().strip()).resolve()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git" / "config"
    outer = [read_text(Path(SYSTEM_CONFIG)), read_text(xdg), read_text(Path.home() / ".gitconfig")]
    local = [read_text(common / "config"), read_text(git_dir / "config.worktree")]
    remotes: dict[str, str | None] = {}
    tracking: dict[str, str] = {}
    push_default: str | None = None
    custom_push = custom_remote = False
    for is_local, text in [*((False, t) for t in outer), *((True, t) for t in local)]:
        for name, sub, key, value in scan_git_config(text):
            if name in ("include", "includeif") or (name == "url" and key in ("insteadof", "pushinsteadof")):
                custom_remote = True
            elif name == "remote" and sub is not None and key == "url":
                if not is_local or sub in remotes:
                    custom_remote = True
                else:
                    found = _GITHUB_RE.search(value)
                    remotes[sub] = f"{found.group(1)}/{found.group(2)}" if found else None
            elif name == "remote" and key == "pushurl":
                custom_remote = True
            elif (name, key) in (("remote", "push"), ("remote", "pushdefault"), ("branch", "pushremote")):
                custom_push = True
            elif name == "branch" and sub is not None and key == "remote":
                if is_local:
                    tracking[sub] = value
                else:
                    custom_push = True
            elif name == "push" and sub is None and key == "default":
                push_default = value.lower()
    return {
        "repo": remotes.get("origin"), "remotes": remotes, "tracking": tracking, "push_default": push_default,
        "custom_push": custom_push, "custom_remote": custom_remote,
    }  # fmt: skip


def scan_git_config(text: str) -> list[tuple[str, str | None, str, str]]:
    entries: list[tuple[str, str | None, str, str]] = []
    section: tuple[str, str | None] = ("", None)
    for line in text.splitlines():
        rest = line.strip()
        match = _SECTION_RE.match(rest)
        if match:
            name, sub = match.group(1).lower(), match.group(2)
            if sub is None and "." in name:
                name, _, sub = name.partition(".")
            section = (name, sub)
            rest = rest[match.end() :].strip()
        entry = _KEY_RE.match(rest)
        if entry:
            value = re.split(r"\s[#;]", entry.group(2) or "")[0].strip().strip('"')
            entries.append((section[0], section[1], entry.group(1).lower(), value))
    return entries


def read_text(path: Path) -> str:
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
