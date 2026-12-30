import argparse
import hashlib
import json
import os
import re
import shlex
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

from bridge.asks import AskError
from bridge.attention import (
    PriorityError,
    load_projects,
    map_arg_to_project,
    map_page_to_ranked_page,
    store_projects,
)
from bridge.batch_setting import describe_batching, lock_config_edit, map_command_to_values, write_top_level_keys
from bridge.board import (
    AddressError,
    MessageStateError,
    Party,
    add_ack,
    convert_item_id_to_question_ref,
    resolve_handle,
    send_message,
)
from bridge.capacity import (
    assess_leads,
    convert_load_to_day_line,
    convert_loads_to_dry_run,
    convert_loads_to_team_line,
    map_domains_to_warnings,
    park_room,
    read_owner_presence,
    record_owner_off,
    record_owner_on,
)
from bridge.cli_asks import add_ask_commands, map_local_time_arg_to_ms
from bridge.cli_board import OWNER_SAID_PREFIX, nudge_recipients, spawn_when_ripe
from bridge.codex import (
    CODEX,
    CODEX_UNPINNED_RESUME,
    CODEX_WORKER_EFFORTS,
    convert_usage_to_day_line,
    read_codex_usage,
    write_worker_launcher,
)
from bridge.colleague_comments import (
    DECIDED,
    SUBSTANTIVE,
    UNDECIDED,
    list_open_calls,
    load_answered_decision,
    load_colleague_comment,
    map_arg_to_comment_key,
    map_entry_to_line,
    record_decision,
    record_draft,
    record_small_call,
)
from bridge.config import (
    Config,
    Remote,
    claude_command,
    config_path,
    db_path,
    load_config,
    map_path_to_shown,
    read_overlay,
    state_dir,
)
from bridge.context_watch import map_screen_to_model_pct
from bridge.db import map_ms_to_local_time, now_ms, run_typed_command, transaction
from bridge.doc_screen import screen_doc_for_warnings
from bridge.dream import (
    FAILED,
    OK,
    NightRun,
    new_night_id,
    read_night_run,
    resolve_dreamers,
    run_dream,
    runs_path,
    spawn_night,
)
from bridge.errors import UsageError
from bridge.feed import answer_post
from bridge.folder_trust import ensure_worker_folder_trusted
from bridge.host_workers import (
    HOST_KIND_PREFIX,
    HostWorker,
    append_conversation,
    build_host_brief_note,
    build_host_cleanup_command,
    build_tab_command,
    delete_record,
    find_mapped_root,
    find_record_by_tab,
    find_remote,
    hash_token,
    is_tab_loop_running,
    list_records,
    make_worker_name,
    map_cwd_to_host_path,
    new_token,
    read_gbridge_source,
    read_host_rule_files,
    read_local_model_flags,
    read_record,
    read_session_state,
    run_on_host,
    write_record,
)
from bridge.identity import current_party, ensure_current_instance
from bridge.inject import measure_chars
from bridge.install import list_guard_globs
from bridge.leads import (
    BRIDGE_RULE,
    NOTES_INJECT_MAX_CHARS,
    Lead,
    LeadError,
    append_handover,
    assistant_dir,
    convert_size_to_notes_warning,
    enroll_lead,
    find_lead_on_surface,
    finish_lead_work,
    get_lead,
    is_assistant_surface,
    is_conversation_locked,
    is_surface_locked,
    lead_dir,
    list_internal_names,
    list_lead_work,
    list_leads,
    map_names_to_brief_rules,
    read_handovers,
    read_notes,
    read_tab_context,
    reset_tool_calls_since_worker,
    restore_tab_after_retirement,
    retire_lead,
    set_lead_domains,
    set_lead_work,
    sync_assistant_terminal,
    sync_lead_terminal,
    write_notes,
)
from bridge.leftovers import (
    StartedProcess,
    find_process_trees,
    read_commands_since,
    shutdown_simulators,
    stop_processes,
)
from bridge.linear_cli import add_linear_commands
from bridge.new_guild import create_guild
from bridge.owner_stats import map_json_to_day_tokens, record_daily_tokens
from bridge.page_check import check_review_doc
from bridge.procinfo import read_process_table
from bridge.project_owner import find_domain_overlaps, warn_on_taken_issues
from bridge.refs import map_text_to_ref
from bridge.registry import (
    WORKER_MODELS,
    HandleTakenError,
    find_assistant_surface,
    is_english_name,
    list_sessions,
    map_config_to_assistant_title,
    map_task_name_to_worker_tab_name,
    reconcile,
    set_handle,
)
from bridge.restore import map_resume_command_to_current_model
from bridge.review_digest import build_digest
from bridge.review_doc_check import (
    find_missing_how_to_test,
    find_unsourced_owner_words,
    map_folder_to_secret_refusal,
    map_owner_words_to_refusal,
)
from bridge.review_force import force_approve
from bridge.review_hand_over import clear_hand_over, record_hand_over
from bridge.review_merge import clear_approval_waiver, record_approval_waiver
from bridge.review_owner import find_owner
from bridge.review_post import (
    ReviewError,
    map_arg_to_ref,
    record_hold,
    record_published_elsewhere,
    record_sentence,
    record_unhold,
    reopen_unsent_post,
)
from bridge.review_queue import map_db_to_reviews, map_row_to_reviews_gap, map_row_to_video_gap
from bridge.review_waiting import record_waiting_line
from bridge.review_worktree import DocError, refuse_stale_doc_head, register_doc, warn_lost_fixes
from bridge.sandbox_card import find_dead_sandbox_claims
from bridge.start_context import CONSTITUTION_PATH
from bridge.stats import convert_week_to_lines
from bridge.status_watchers import read_watcher
from bridge.tabinput import is_tab_selected, run_agterm, type_when_idle
from bridge.watcher import find_conversation_tab, map_tree_to_parent, read_screen_tail, read_tree
from bridge.weekly_task import WeeklyTaskRefused, send_weekly_task
from bridge.workers import (
    WORKER_CAP,
    ChildTab,
    ClosedWorker,
    HostResume,
    check_background_work,
    check_host_work,
    count_busy_agents,
    find_closed_worker,
    find_conversation_runs,
    find_detached_processes,
    find_live_lead,
    find_mid_turn,
    find_reopened_tabs,
    find_tab_sessions,
    find_tab_start_ms,
    find_tab_transcripts,
    find_undelivered_reports,
    forget_closed_workers,
    hand_closed_workers_to_lead,
    hold_reopen_lock,
    is_host_resume,
    is_lead_of_closed,
    is_reopen_queued,
    list_closed_workers,
    list_live_workers,
    map_detached_processes_to_work,
    map_host_tab_to_closed_records,
    map_resume_command_to_cwd,
    map_resume_command_to_host_resume,
    map_tab_to_closed_records,
    map_tree_to_child_tab,
    map_tree_to_tab,
    map_workers_to_cap_refusal,
    mark_reopened,
    queue_worker_launch,
    record_closed_workers,
    start_worker_tab,
    unmark_reopened,
)

WAKE_WAIT_S = 120
MODEL_SWITCH_WAIT_S = 20
WORKER_START_WAIT_S = 45
BY_HAND = "by hand: creates a tab with no lead:"
NO_LEAD_PREFIX = "no lead: "
HOST_WORKER_START_WAIT_S = 120
# No Claude in Chrome: it drives the owner's own browser, and their screen is often shared.
WORKER_CLAUDE_FLAGS = "--dangerously-skip-permissions --no-chrome"
# Playwright's MCP opens a visible browser window, so workers go without it.
WORKER_DISABLED_PLUGINS = ("playwright@claude-plugins-official",)
WORKER_PAGES_RULE = (
    "Pages are local, never claude.ai: write _pages/<slug>/index.html and run `bridge page add <slug>` (on a worker "
    "host, push the page or tell your lead its path); the Artifact tool is refused."
)
WORKER_SIZES_RULE = "Sizes are in kLOC (lines of code added or changed), never in days or weeks of someone's time."
# Without a terminal on stdin, codex exec waits for more input forever: two reviews hung for hours at 0% CPU.
# 1800 s as in the bridge skill: a run queued behind the install's Codex cap waits inside the timeout.
WORKER_CODEX_RULE = (
    "Run codex exec with </dev/null and under a timeout (timeout 1800 codex exec ... </dev/null); "
    "without them it waits on stdin forever."
)
WORKER_REVIEW_ROUNDS_RULE = (
    "After three review rounds in a row that each found a P1, stop patching and consider rolling back to the simplest "
    "implementation that keeps the gain; this also guards against scope creep. Tell your lead which way you went and "
    "why."
)
WORKER_PAST_WORK_RULE = (
    "Before stating a fact about your own past work (merged, deployed, checked, done), read the record (gh for PRs, "
    "guild ask show for asks), not notes or memory."
)
# git add -A once committed a stray empty file an unquoted heredoc had made; the push guard refuses such a file too.
WORKER_STAGING_RULE = "Stage files by path; never git add -A or git add ."
WORKER_PR_RULE = (
    "Open a PR as a draft while you work; mark it ready only when the work is complete (review and sandbox runs start "
    "then). Push when a piece of work is complete, not after every small fix."
)


def main(argv: list[str] | None = None) -> int:
    config = load_config()
    args = parse_args(sys.argv[1:] if argv is None else argv, config)
    return run_typed_command("guild", args.func.__name__, db_path(), lambda conn: run_command(args, conn, config))


def run_command(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    try:
        return int(args.func(args, conn, config))
    except (UsageError, LeadError, ReviewError, DocError, PriorityError, AskError) as exc:
        print(f"guild: {exc}", file=sys.stderr)
        return 2


def parse_args(argv: list[str], config: Config | None = None) -> argparse.Namespace:
    # `guild worker` takes a free task name, so these two words cannot be argparse subcommands of it.
    if argv[:1] == ["worker"] and argv[1:2] in (["close"], ["closed"], ["reopen"], ["attach"]):
        return build_worker_lifecycle_parser().parse_args(argv[1:])
    return build_parser(config or Config()).parse_args(argv)


def build_worker_lifecycle_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="guild worker")
    sub = parser.add_subparsers(dest="worker_command", required=True)
    p = sub.add_parser(
        "close",
        help="close your own nested tab and keep what resumes it",
        description="Close your own nested tab and keep what resumes it. On this machine it also stops what the tab "
        "left detached and shuts down a booted simulator that its commands name.",
    )
    p.add_argument("tab", help="the tab's name or agterm id")
    p.add_argument("--force", action="store_true", help="close even if it is mid-turn or has a live background run")
    p.add_argument(
        "--to",
        metavar="LEAD",
        help="hand it to that lead (yours or the assistant's call): it becomes the worker's lead, is told, and brings "
        "it back with its whole conversation by guild worker reopen from its own tab",
    )
    p.set_defaults(func=cmd_worker_close)
    p = sub.add_parser("closed", help="closed workers, newest first, with the command that reopens each")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_worker_closed)
    p = sub.add_parser("reopen", help="resume a closed worker in a tab nested under yours (its lead or the assistant)")
    p.add_argument("worker", help="its id from guild worker closed, or its tab name")
    p.set_defaults(func=cmd_worker_reopen)
    p = sub.add_parser("attach", help="a host worker whose tab was closed: open it again under yours")
    p.add_argument("worker", nargs="?", help="its g-... name; none lists host workers without a tab")
    p.set_defaults(func=cmd_worker_attach)
    return parser


def build_parser(config: Config) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="guild", description="Team leads on top of bridge")
    sub = parser.add_subparsers(dest="command", required=True)
    add_ask_commands(sub, config.owner_name)
    add_linear_commands(sub)

    p = sub.add_parser("leads", help="list team leads")
    p.add_argument("--json", action="store_true")
    p.add_argument("--all", action="store_true", help="include retired leads")
    p.set_defaults(func=cmd_leads)

    workspace = config.guild_workspace.replace("%", "%%")
    lead = sub.add_parser("lead", help="enroll, sync or retire a team lead")
    lead_sub = lead.add_subparsers(dest="lead_command", required=True)
    p = lead_sub.add_parser("add", help=f"make a tab a team lead: name, tint, a place in the {workspace} workspace")
    p.add_argument("name", help="one capitalised word, e.g. Ada")
    p.add_argument("--tab", required=True, help="handle of the tab that becomes the lead")
    p.add_argument("--scope", required=True)
    p.add_argument("--ref", action="append", default=[], help="Linear project or issue; repeat")
    p.add_argument("--alias", help="spelling for dictation, e.g. Sami")
    p.add_argument("--tint")
    p.set_defaults(func=cmd_lead_add)
    p = lead_sub.add_parser("sync", help=f"apply a lead's tab name, tint and place in {workspace} again")
    p.add_argument("name")
    p.set_defaults(func=cmd_lead_sync)
    p = lead_sub.add_parser("retire", help="undo enrollment; the tab goes back, the name is never reused")
    p.add_argument("name")
    p.add_argument("--force", action="store_true", help="retire even if the tab could not be restored")
    p.set_defaults(func=cmd_lead_retire)
    p = lead_sub.add_parser(
        "domains", help="the projects a lead takes new work from: priority project names or Linear project refs"
    )
    p.add_argument("name")
    p.add_argument("domains", nargs="*", help="none shows them; given ones replace them (the assistant or the lead)")
    p.add_argument("--clear", action="store_true", help="remove every domain")
    p.set_defaults(func=cmd_lead_domains)
    p = lead_sub.add_parser("park", help="no 'has room' notices for a lead left idle on purpose, until a date")
    p.add_argument("name")
    parked = p.add_mutually_exclusive_group(required=True)
    parked.add_argument("--until", metavar="YYYY-MM-DD[THH:MM]", help="local time")
    parked.add_argument("--clear", action="store_true", help="notices again")
    p.set_defaults(func=cmd_lead_park)
    p = lead_sub.add_parser("wake", help="type a first prompt into a lead's idle tab, so its role arrives")
    p.add_argument("name")
    p.set_defaults(func=cmd_lead_wake)
    p = lead_sub.add_parser(
        "model", help="type /model <model> into lead tabs once each is idle with an empty box; locked tabs are skipped"
    )
    p.add_argument("model", help="a model id or alias, e.g. claude-opus-5-6")
    p.add_argument("names", nargs="*", help="lead names or the assistant's handle")
    p.add_argument("--all", action="store_true", help="every active lead and the assistant")
    p.set_defaults(func=cmd_lead_model)

    p = sub.add_parser(
        "worker",
        help="start a task in its own tab nested under yours, and check that it started; "
        "`guild worker close <tab>` closes one, `guild worker closed` lists them, `guild worker reopen <id>` "
        "resumes one",
    )
    p.add_argument("name", help="the task, in English; the worker's handle, and its tab's name after the model letter")
    p.add_argument("--prompt", required=True, help="the brief; - reads stdin")
    p.add_argument(
        "--model",
        choices=list(WORKER_MODELS),
        help="its Claude model, required for a Claude worker; the tab shows O, S or H. "
        "A Codex worker uses the model of your Codex home; this sets only its effort (opus high, sonnet medium, "
        "haiku low), and without it the home's effort applies",
    )
    p.add_argument(
        "--engine",
        choices=("claude", "codex"),
        help="default: Codex while your own tab runs Codex and a Codex home is configured for you, else Claude",
    )
    p.add_argument("--cwd", help="default: this directory")
    p.add_argument("--local", action="store_true", help="run Claude on this Mac even when a worker host is configured")
    p.add_argument(
        "--deny",
        action="append",
        default=[],
        metavar="RULE",
        help="a Claude Code deny rule for this worker only, on top of worker_denied_tools, e.g. Agent or "
        "'Bash(pytest:*)'; repeat; it stays on reopen; Claude workers only",
    )
    p.add_argument(
        "--urgent-no-lead",
        metavar="REASON",
        help="the assistant only, who otherwise starts no worker: why this urgent work cannot wait for a lead; "
        "guild urgent lists it",
    )
    p.set_defaults(func=cmd_worker)

    p = sub.add_parser("answer", help="relay the user's answer to a post in the feed (the assistant only)")
    p.add_argument("id", type=int)
    p.add_argument("text")
    p.set_defaults(func=cmd_answer)

    comment = sub.add_parser("comment", help="your call on a colleague's comment on our PR; the page shows it")
    comment_sub = comment.add_subparsers(dest="comment_command", required=True)
    p = comment_sub.add_parser("small", help="a small one (typo, rename, factual question) you handled")
    p.add_argument("comment", help="the comment's link or id")
    p.add_argument("did", help="what you did")
    p.set_defaults(func=cmd_comment_small)
    p = comment_sub.add_parser(
        "draft", help="a substantive one: your draft reply and plan go to the owner, who chooses; bridge posts after"
    )
    p.add_argument("comment", help="the comment's link or id")
    p.add_argument("--reply-file", required=True, help="the draft reply, as it would go on GitHub")
    p.add_argument("--plan", required=True, help="what you would do about it")
    p.set_defaults(func=cmd_comment_draft)
    p = comment_sub.add_parser(
        "decision", help="settle comments with the owner's answer on one decision card (the assistant only)"
    )
    p.add_argument("decision", type=int, help="the card's number: 12 for Q#12")
    p.add_argument("comments", nargs="+", metavar="comment", help="a comment's link or id")
    p.set_defaults(func=cmd_comment_decision)
    p = comment_sub.add_parser("list", help="colleague comments still waiting on you or on the owner")
    p.add_argument("--all", action="store_true", help="every lead's, not only yours")
    p.set_defaults(func=cmd_comment_list)

    review = sub.add_parser("review", help="the PR review queue on the page")
    review_sub = review.add_subparsers(dest="review_command", required=True)
    p = review_sub.add_parser("list", help="what the queue shows")
    p.set_defaults(func=cmd_review_list)
    p = review_sub.add_parser("sentence", help="the one sentence of project context for a PR's Slack post")
    p.add_argument("pr", help="URL, repo#n or a number")
    p.add_argument("text")
    p.set_defaults(func=cmd_review_sentence)
    p = review_sub.add_parser("doc", help="register a large PR's HTML document; the page serves this copy")
    p.add_argument("pr")
    p.add_argument("file")
    p.add_argument(
        "--no-video",
        metavar="REASON",
        help="why this doc has no video, shown to the owner; kept until a doc with a video is registered",
    )
    p.set_defaults(func=cmd_review_doc)
    p = review_sub.add_parser("published", help="record a Slack post made by hand, so it is never posted again")
    p.add_argument("pr")
    p.add_argument("link")
    p.add_argument(
        "--decision",
        type=int,
        help=f"the decision card on which {config.owner_name} chose to publish this PR: it counts as their Publish",
    )
    p.set_defaults(func=cmd_review_published)
    p = review_sub.add_parser("ready", help="retired: mark the draft ready on GitHub with gh pr ready instead")
    p.add_argument("pr")
    p.add_argument("--undo", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_review_ready)
    p = review_sub.add_parser(
        "hold", help=f"keep a PR for {config.owner_name}'s own review, never ready to merge (its lead or the assistant)"
    )
    p.add_argument("pr")
    p.add_argument("why")
    p.add_argument("--breaks", default="", help="what breaks if it merges now: needed to wait for a release or a date")
    p.set_defaults(func=cmd_review_hold)
    p = review_sub.add_parser("unhold", help="lift a hold before the review ends it (its lead or the assistant)")
    p.add_argument("pr")
    p.set_defaults(func=cmd_review_unhold)
    p = review_sub.add_parser(
        "waive",
        help=f"merge without a GitHub approval because {config.owner_name} said so in an answered decision "
        "(its lead or the assistant)",
    )
    p.add_argument("pr")
    p.add_argument("--decision", type=int, required=True, help="the answered decision or blocked post on the page")
    p.set_defaults(func=cmd_review_waive)
    p = review_sub.add_parser("unwaive", help="take the waiver back: the PR needs a GitHub approval again")
    p.add_argument("pr")
    p.set_defaults(func=cmd_review_unwaive)
    p = review_sub.add_parser(
        "hand-over",
        help=f"a colleague took the PR over, as {config.owner_name} said in an answered decision: the page lists it "
        "apart, no reminder speaks of it, and it is never merged from here (its lead or the assistant)",
    )
    p.add_argument("pr")
    p.add_argument("to", metavar="name", help="who took it over")
    p.add_argument("--decision", type=int, required=True, help="the answered decision or blocked post on the page")
    p.set_defaults(func=cmd_review_hand_over)
    p = review_sub.add_parser("take-back", help="undo a hand-over: the PR is back in the queue")
    p.add_argument("pr")
    p.set_defaults(func=cmd_review_take_back)
    p = review_sub.add_parser(
        "force-approve",
        help=f"post {config.review_bot_name}'s approval without a review, on {config.owner_name}'s direct order "
        "(the assistant only); merges nothing",
    )
    p.add_argument("pr", help="owner/repo#n or URL")
    p.add_argument("--owner-said", required=True, metavar="WORDS", help="the order, quoted verbatim; posted on the PR")
    p.set_defaults(func=cmd_review_force_approve)
    p = review_sub.add_parser(
        "repost",
        help="send again a post whose sender stopped (look in the channel first) or that a dry run only logged",
    )
    p.add_argument("pr")
    p.set_defaults(func=cmd_review_repost)

    p = sub.add_parser("digest", help="the review channel's digest of published PRs nobody approved; posts nothing")
    p.set_defaults(func=cmd_digest)
    p = sub.add_parser("day", help=f"{config.owner_name} is on again; how loaded each lead is and its next work")
    p.set_defaults(func=cmd_day)

    p = sub.add_parser(
        "batch", help="show or change how mail batches for an idle tab: on, off, or minutes and messages"
    )
    batch_sub = p.add_subparsers(dest="batch_command")
    batch_sub.add_parser("on", help="batch again, with the last minutes it had when on")
    batch_sub.add_parser("off", help="wake an idle tab for each message at once")
    p = batch_sub.add_parser("set", help="change the wait, the count or both; 0 minutes is off")
    p.add_argument("--minutes", type=float, help="the longest a message waits for its batch")
    p.add_argument("--messages", type=int, help="messages waiting that wake the tab")
    sub.choices["batch"].set_defaults(func=cmd_batch)

    p = sub.add_parser("stats", help="numbers for the weekly report")
    stats_sub = p.add_subparsers(dest="stats_command", required=True)
    p = stats_sub.add_parser("week", help="PRs merged, their commits, and how often the owner did not understand")
    p.add_argument("--days", type=int, default=7, help="how many days back (default 7)")
    p.set_defaults(func=cmd_stats_week)
    p = stats_sub.add_parser(
        "record-tokens", help="write per-day token counts, given as JSON on stdin, to the stats page's record"
    )
    p.set_defaults(func=cmd_stats_record_tokens)

    p = sub.add_parser("dream", help="the night's dreams, in parallel and detached; default: config dream_leads")
    p.add_argument("leads", nargs="*", help="lead names, the assistant's handle, or all; none means config dream_leads")
    waiting = p.add_mutually_exclusive_group()
    waiting.add_argument("--wait", action="store_true", help="dream here, one after another, and print each outcome")
    waiting.add_argument(
        "--wait-all", action="store_true", help="dream in parallel and return when all are done or cut at the limit"
    )
    p.set_defaults(func=cmd_dream)

    p = sub.add_parser("new", help="make a second Guild on this Mac, whole in ~/.guild-<name>")
    p.add_argument("name", help="lowercase letters, digits and dashes, up to 21")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser(
        "capacity", help="a dry run of the capacity signal: who has room for planned work now, why, what to suggest"
    )
    p.set_defaults(func=cmd_capacity)

    p = sub.add_parser("notes", help="a lead's or the assistant's notes that outlive conversations")
    p.add_argument("lead", nargs="?", help="default: your own")
    p.add_argument("--write", action="store_true", help="replace your notes from stdin")
    p.add_argument("--append", action="store_true", help="add stdin to the end of your notes, keeping the rest")
    p.add_argument("--handovers", action="store_true", help="show handovers from other tabs")
    p.set_defaults(func=cmd_notes)

    work = sub.add_parser("work", help="the main chunks of work a lead declares; the page shows these")
    work_sub = work.add_subparsers(dest="work_command", required=True)
    p = work_sub.add_parser(
        "set", help="add a chunk, or update it by name; given refs replace its refs; one open chunk per issue"
    )
    p.add_argument("name", help="a few plain words, e.g. 'Nightly export worker'")
    p.add_argument("refs", nargs="*", help="PROJ-34, Acme-Org/monorepo#45, #45 (your repo), or a URL")
    p.add_argument("--about", help="what the chunk is and why, one line; the page shows it beside the name")
    p.add_argument("--lead", help="default: your own")
    p.set_defaults(func=cmd_work_set)
    p = work_sub.add_parser("done", help="a chunk ended; it leaves the page")
    p.add_argument("name")
    p.add_argument("--lead", help="default: your own")
    p.set_defaults(func=cmd_work_done)
    p = work_sub.add_parser("list", help="the open chunks")
    p.add_argument("--lead", help="default: your own")
    p.set_defaults(func=cmd_work_list)

    p = sub.add_parser("ack", help="a lead's one line on a board post; shown faint, delivered to nobody")
    p.add_argument("id", type=int)
    p.add_argument("text")
    p.set_defaults(func=cmd_ack)

    priority = sub.add_parser("priority", help="the ordered projects behind the page's PR numbers")
    priority_sub = priority.add_subparsers(dest="priority_command", required=True)
    p = priority_sub.add_parser("set", help="replace the list, first project first (the assistant only)")
    p.add_argument("projects", nargs="+", metavar="name=PROJ-1,PROJ-2")
    p.set_defaults(func=cmd_priority_set)
    p = priority_sub.add_parser("show", help="the list as the page ranks by it")
    p.set_defaults(func=cmd_priority_show)

    p = sub.add_parser(
        "urgent",
        help="questions marked urgent, messages sent --now and the assistant's own worker starts, newest first, to "
        "audit against the criteria",
    )
    p.add_argument("--days", type=int, default=14)
    p.set_defaults(func=cmd_urgent)

    assistant = sub.add_parser("assistant", help="Right Hand's tab")
    assistant_sub = assistant.add_subparsers(dest="assistant_command", required=True)
    p = assistant_sub.add_parser(
        "sync", help=f"name Right Hand's tab after it, tint it, move it to {workspace} and pin its handle"
    )
    p.set_defaults(func=cmd_assistant_sync)

    p = sub.add_parser("handover", help="hand your work to a lead, from stdin")
    p.add_argument("lead")
    p.set_defaults(func=cmd_handover)
    return parser


def cmd_new(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    home, notes = create_guild(str(args.name), config)
    print(f"made {home}")
    for note in notes:
        print(f"note: {note}")
    print(
        f"1. In the Guild checkout: GUILD_HOME={shlex.quote(str(home))} scripts/deploy.sh\n"
        f"2. Start claude-{args.name} --dangerously-skip-permissions, the mode workers run in, in a new agterm tab: "
        "log in once, then answer Claude's one-time 'Bypass Permissions mode' warning yourself, bridge never does; "
        "until you accept it, no worker starts. "
        "Claude's note that ~/.claude/CLAUDE.md no longer loads is expected: this Guild starts without the "
        "first one's rules\n"
        f'3. So that this Guild\'s agents stay out of it, add "{map_path_to_shown(home)}" to secret_dirs in '
        f"{map_path_to_shown(config_path())}, then run bridge install-hooks"
    )
    return 0


def cmd_assistant_sync(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    reconcile(conn, config, now_ms())
    handle = config.assistant_handle
    row = find_assistant_surface(conn, config)
    if row is None or not row["agterm_session"]:
        raise UsageError(
            f"no running Claude in an agterm tab has the handle {handle}: open a tab named {handle}, start claude "
            "there, and run this once `bridge sessions` lists it"
        )
    if is_surface_locked(conn, config, str(row["surface"])):
        raise UsageError(f"{handle}'s tab is locked, and Guild ignores locked tabs")
    try:
        with transaction(conn):
            set_handle(conn, str(row["surface"]), handle, now_ms(), take_from_ended=True)
    except HandleTakenError as exc:
        raise UsageError(str(exc)) from exc
    if _report_sync_problems(sync_assistant_terminal(config, str(row["agterm_session"])), "guild assistant sync"):
        return 1
    print(
        f"Right Hand: tab {map_config_to_assistant_title(config)!r} in {config.guild_workspace}, handle {handle} pinned"
    )
    return 0


def cmd_leads(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    now = now_ms()
    reconcile(conn, config, now)
    sessions = {s.surface: s for s in list_sessions(conn, now)}
    rows: list[dict[str, object]] = []
    for lead in list_leads(conn, include_retired=bool(args.all)):
        session = sessions.get(lead.surface)
        locked = is_surface_locked(conn, config, lead.surface)
        rows.append(
            {
                **asdict(lead),
                "locked": locked,
                "status": "locked"
                if locked
                else ("retired" if lead.retired_at else (session.status if session else "offline")),
                "focus": None if locked or session is None else session.focus,
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print('no team leads yet: guild lead add <Name> --tab <handle> --scope "…"')
    for row in rows:
        print(f"{row['display_name']:<10} {row['status']:<8} {row['scope']}")
        if row["focus"]:
            print(f"{'':<10} {'':<8} {row['focus']}")
    return 0


def cmd_lead_add(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    now = now_ms()
    reconcile(conn, config, now)
    tab = conn.execute(
        """
        SELECT agterm_session FROM surfaces WHERE handle = ?1
           OR (NOT EXISTS (SELECT 1 FROM surfaces WHERE handle = ?1)
               AND surface = (SELECT surface FROM handle_aliases WHERE handle = ?1))
        """,
        (str(args.tab).lower(),),
    ).fetchone()
    previous_context = read_tab_context(config, str(tab[0])) if tab and tab[0] else None
    with transaction(conn):
        lead = enroll_lead(
            conn,
            config,
            str(args.name),
            str(args.tab),
            str(args.scope),
            list(args.ref),
            args.alias,
            args.tint,
            previous_context,
            now,
        )
    nudge_recipients([resolve_handle(conn, lead.name)])
    print(f"{lead.display_name} leads: {lead.scope}")
    status = _sync_terminal(conn, config, lead)
    print(f"If the tab is idle, its role arrives with its next prompt: guild lead wake {lead.name}")
    return status


def cmd_lead_sync(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = _active_lead(conn, config, str(args.name))
    return _sync_terminal(conn, config, lead)


def cmd_lead_retire(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = get_lead(conn, str(args.name))
    if lead.retired_at is not None:
        raise LeadError(f"{lead.display_name} is already retired")
    # A locked tab is left alone; a failed restore keeps the lead, so running this again retries it.
    if lead.surface and not is_surface_locked(conn, config, lead.surface):
        problems = restore_tab_after_retirement(config, lead, _agterm_session_of(conn, lead))
        for problem in problems:
            print(f"warning: {problem}", file=sys.stderr)
        if problems and not args.force:
            print("not retired; run it again, or add --force", file=sys.stderr)
            return 1
    with transaction(conn):
        retire_lead(conn, lead.name, now_ms())
    reconcile(conn, config, now_ms())
    print(f"{lead.display_name} retired; the name will not be reused")
    return 0


def cmd_lead_domains(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = _active_lead(conn, config, str(args.name))
    domains = [str(d) for d in args.domains]
    if domains or args.clear:
        if domains and args.clear:
            raise UsageError("give domains or --clear, not both")
        me = current_party(conn)
        mine = find_lead_on_surface(conn, _my_surface(conn))
        if me.handle != config.assistant_handle and (mine is None or mine.name != lead.name):
            raise UsageError(f"only {config.assistant_handle} or {lead.display_name} sets its domains")
        with transaction(conn):
            lead = set_lead_domains(conn, lead.name, domains)
        warnings = [
            *map_domains_to_warnings(list(lead.domains), load_projects(conn)),
            *find_domain_overlaps(lead, list_leads(conn)),
        ]
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
    print(f"{lead.display_name}: {', '.join(lead.domains) or 'no domains'}")
    return 0


def cmd_lead_park(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = _active_lead(conn, config, str(args.name))
    me = current_party(conn)
    mine = find_lead_on_surface(conn, _my_surface(conn))
    if me.handle != config.assistant_handle and (mine is None or mine.name != lead.name):
        raise UsageError(f"only {config.assistant_handle} or {lead.display_name} parks it")
    until = None if args.clear else map_local_time_arg_to_ms(str(args.until))
    with transaction(conn):
        park_room(conn, lead.name, until)
    when = "notices again" if until is None else f"parked until {map_ms_to_local_time(until, '%Y-%m-%d %H:%M')}"
    print(f"{lead.display_name}: 'has room' {when}")
    return 0


def cmd_batch(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    action = args.batch_command
    if action is not None:
        path = config_path()
        with lock_config_edit(path):
            values = map_command_to_values(
                load_config(), str(action), getattr(args, "minutes", None), getattr(args, "messages", None)
            )
            write_top_level_keys(path, values)
        config = load_config()
    print(describe_batching(config))
    if action is not None:
        print("bridge serve takes this within 30 s; no restart")
    return 0


def cmd_capacity(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    now = now_ms()
    loads = assess_leads(conn, config, now, read_tree(config))
    print("dry run: nothing is sent; bridge serve sends these every 5 minutes")
    for line in convert_loads_to_dry_run(conn, config, loads, read_owner_presence(conn, config, now), now):
        print(line)
    return 0


def cmd_stats_week(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    if int(args.days) < 1:
        raise UsageError("--days is at least 1")
    for line in convert_week_to_lines(conn, config, now_ms(), int(args.days)):
        print(line)
    return 0


def cmd_stats_record_tokens(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    try:
        day_tokens = map_json_to_day_tokens(sys.stdin.read())
    except ValueError as exc:
        raise UsageError(f"guild stats record-tokens: {exc}") from exc
    with transaction(conn):
        written, frozen = record_daily_tokens(conn, config, day_tokens, now_ms())
    print(f"recorded {len(written)} days" + (f"; {len(frozen)} frozen days left as they were" if frozen else ""))
    return 0


def cmd_day(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    with transaction(conn):
        record_owner_on(conn, "guild day", now_ms())
    try:
        with transaction(conn):
            weekly = send_weekly_task(conn, config, now_ms())
    except WeeklyTaskRefused as exc:
        print(exc)
        weekly = None
    if weekly:
        print(weekly[0])
    loads = assess_leads(conn, config, now_ms(), read_tree(config))
    print(convert_loads_to_team_line(loads))
    for load in loads:
        print(convert_load_to_day_line(load))
    with transaction(conn):
        waiting_line = record_waiting_line(conn, config, now_ms())
    if waiting_line:
        print(waiting_line)
    if config.codex_usage_homes:
        homes = [Path(home).expanduser() for home in config.codex_usage_homes]
        print(convert_usage_to_day_line(read_codex_usage(homes), now_ms()))
    return 0


def cmd_lead_wake(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = _active_lead(conn, config, str(args.name))
    text = f"Guild: you are {lead.display_name}, a team lead now. Your role is in the context above; start with it."

    def still_a_lead() -> bool:
        current = get_lead(conn, lead.name)
        return current.retired_at is None and not is_surface_locked(conn, config, current.surface)

    session = _agterm_session_of(conn, lead)

    def may_probe_box() -> bool:
        # A fresh tab shows Claude Code's grey suggestion, which reads as a draft until one probe key tells them apart.
        status = conn.execute(
            "SELECT status FROM instances WHERE surface = ? AND ended_at IS NULL ORDER BY first_seen_at DESC LIMIT 1",
            (lead.surface,),
        ).fetchone()
        return status is not None and status["status"] == "idle" and not is_tab_selected(config, session)

    result = type_when_idle(
        config, session, str(lead.surface), text, still_a_lead, wait_s=WAKE_WAIT_S, may_probe_box=may_probe_box
    )
    print(f"{lead.display_name}: {result}")
    return 0 if result == "typed" else 1


_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,63}")


def cmd_lead_model(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    model = str(args.model)
    if not _MODEL_RE.fullmatch(model):
        raise UsageError(f"{model!r} is not a model id or alias")
    names = [str(n) for n in args.names]
    if args.all:
        names = [*dict.fromkeys([*(lead.name for lead in list_leads(conn)), config.assistant_handle, *names])]
    if not names:
        raise UsageError("name the tabs, or --all")
    failed = 0
    for name in names:
        row = conn.execute("SELECT surface, agterm_session FROM surfaces WHERE handle = ?", (name,)).fetchone()
        if row is None or not row["agterm_session"]:
            print(f"{name}: no agterm tab")
            failed += 1
            continue
        surface, session = str(row["surface"]), str(row["agterm_session"])
        if is_surface_locked(conn, config, surface):
            print(f"{name}: locked, skipped")
            continue

        def unlocked(surface: str = surface) -> bool:
            return not is_surface_locked(conn, config, surface)

        def still_wanted(session: str = session, unlocked: Callable[[], bool] = unlocked) -> bool:
            # The dialog covers the input box, so waiting for the box to come back would last the whole wait.
            return unlocked() and not _SWITCH_DIALOG_RE.search(read_screen_tail(config, session))

        def may_probe_box(surface: str = surface, session: str = session) -> bool:
            status = conn.execute(
                "SELECT status FROM instances WHERE surface = ? AND ended_at IS NULL ORDER BY first_seen_at DESC "
                "LIMIT 1",
                (surface,),
            ).fetchone()
            return status is not None and status["status"] == "idle" and not is_tab_selected(config, session)

        if is_on_model(read_screen_tail(config, session), model):
            print(f"{name}: already on it")
            continue
        result = type_when_idle(
            config, session, surface, f"/model {model}", still_wanted, wait_s=WAKE_WAIT_S, may_probe_box=may_probe_box
        )
        if result in ("typed", "stuck") or (result == "unwanted" and unlocked()):
            result = confirm_model_switch(config, session, model) or result
        if result in ("typed", "stuck"):
            # A busy tab takes /model as its next prompt: it switches when its turn ends, not within this wait.
            result = "queued: it switches when its current turn ends; its footer shows the model"
        print(f"{name}: {result}")
        failed += result != "switched" and not result.startswith("queued")
    return 0 if not failed else 1


def is_on_model(screen: str, model: str) -> bool:
    """The status line under the box names the model as Claude Code shows it: claude-opus-5-5 reads "Opus 5.5"."""
    found = map_screen_to_model_pct(screen)
    return found is not None and convert_model_to_label(model) in found[0].lower()


def convert_model_to_label(model: str) -> str:
    parts = model.lower().removeprefix("claude-").split("[")[0].split("-")
    words = [p for p in parts if not p.isdigit()]
    version = ".".join(p for p in parts if p.isdigit())
    return " ".join([*words, version]) if version else " ".join(words)


_SWITCH_DIALOG_RE = re.compile(r"\u276f\s*1\.\s*Yes, switch to ")
_SWITCHED_RE = re.compile(r"Set model to |Kept model as ")


def confirm_model_switch(config: Config, session: str, model: str = "") -> str | None:
    """A conversation cached for one model asks before re-reading it on another; the switch is what was asked for."""
    deadline = time.monotonic() + MODEL_SWITCH_WAIT_S
    confirmed = False
    while time.monotonic() < deadline:
        screen = read_screen_tail(config, session)
        if _SWITCHED_RE.search(screen) or (model and is_on_model(screen, model)):
            return "switched"
        if not confirmed and _SWITCH_DIALOG_RE.search(screen):
            run_agterm(config, ["session", "type", "--target", session, "\r"])
            confirmed = True
        time.sleep(1)
    return None


WORKER_NAME_MIN_CHARS = 3
WORKER_BRIEF_MIN_CHARS = 10
"""A launch with a one-letter name or prompt was a typo that took a laptop slot, more than once."""
WORKER_NAMES_NOT_TASKS = frozenset({"list", "ls", "show", "status", "help", "close", "closed", "reopen", "test"})


def _resets_tool_calls_since_worker(
    command: Callable[[argparse.Namespace, sqlite3.Connection, Config], int],
) -> Callable[[argparse.Namespace, sqlite3.Connection, Config], int]:
    def run(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
        code = command(args, conn, config)
        if code == 0:
            surface = _my_surface(conn)
            with transaction(conn):
                reset_tool_calls_since_worker(conn, surface)
        return code

    return run


@_resets_tool_calls_since_worker
def cmd_worker(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    no_lead_reason = read_no_lead_reason(args, config, me)
    code = _start_worker(args, conn, config, me)
    if no_lead_reason:
        # Delivered to nobody: it is the record guild urgent lists.
        body = f"urgent start of the worker {' '.join(str(args.name).split())!r} with no lead"
        with transaction(conn):
            send_message(
                conn, me, [], "info", body, now_ms(), goes_now=True, prod_alarm=NO_LEAD_PREFIX + no_lead_reason
            )
    return code


def read_no_lead_reason(args: argparse.Namespace, config: Config, me: Party) -> str | None:
    """The assistant gives work to a lead: it starts a worker itself only with the reason no lead can take it."""
    assistant = config.assistant_handle
    if me.handle != assistant:
        if args.urgent_no_lead is not None:
            raise UsageError(f"--urgent-no-lead is {assistant}'s only: start your worker without it")
        return None
    if args.urgent_no_lead is None:
        raise UsageError(
            f'{assistant} starts no workers: give the task to a lead with bridge send <lead> "<task>" (guild leads '
            'lists them). Only for urgent work when no lead answers, add --urgent-no-lead "<reason>".'
        )
    reason = str(args.urgent_no_lead).strip()
    if not reason:
        raise UsageError('--urgent-no-lead "<reason>" needs the reason: what is urgent and that no lead answers')
    return reason


def _start_worker(args: argparse.Namespace, conn: sqlite3.Connection, config: Config, me: Party) -> int:
    parent = os.environ.get("AGTERM_SESSION_ID")
    if not parent:
        raise UsageError("guild worker runs from an agterm tab")
    name = " ".join(str(args.name).split())
    if not name or not is_english_name(name):
        raise UsageError("a worker's tab name is in English")
    if len(name) < WORKER_NAME_MIN_CHARS or name.casefold() in WORKER_NAMES_NOT_TASKS:
        raise UsageError(
            f"'{name}' is no task name: name the worker for what it does; `guild worker closed` lists closed workers "
            "and `bridge sessions` the live ones"
        )
    prompt = sys.stdin.read() if args.prompt == "-" else str(args.prompt)
    if len(prompt.strip()) < WORKER_BRIEF_MIN_CHARS:
        raise UsageError(
            f"a worker needs a brief, not {len(prompt.strip())} characters: write it to a file and pass it with "
            "--prompt - < brief.md"
        )
    if unsourced := find_unsourced_owner_words(prompt, config.owner_names):
        raise UsageError(map_owner_words_to_refusal(unsourced, config.owner_name))
    # Without a tree agterm is down, and creating the tab fails on its own.
    tree = read_tree(config)
    live = list_live_workers(conn, tree, parent) if tree else []
    if len(live) >= WORKER_CAP:
        raise UsageError(map_workers_to_cap_refusal(live, WORKER_CAP, now_ms()))
    cwd = Path(os.path.abspath(os.path.expanduser(args.cwd or os.getcwd())))
    codex_home = find_worker_codex_home(conn, config, me)
    if args.engine == "claude":
        codex_home = None
    elif args.engine == "codex" and codex_home is None:
        raise UsageError(
            f"--engine codex needs a Codex home for {me.handle} in worker_codex_homes and your own tab running Codex"
        )
    if codex_home is None and not args.model:
        raise UsageError("--model is required for a Claude worker: opus, sonnet or haiku")
    model = WORKER_MODELS[args.model] if args.model else ""
    # A Codex worker runs its home's model: --model only sets its effort, so the tab gets no model letter.
    tab_name = map_task_name_to_worker_tab_name(name, args.model if codex_home is None else None)
    engine_model = f"claude, {args.model}"
    effort = None
    if codex_home is not None:
        effort = CODEX_WORKER_EFFORTS.get(args.model or "")
        engine_model = f"codex, effort {effort}" if effort else "codex, the home's effort"
    if args.deny and codex_home is not None:
        raise UsageError("--deny sets Claude Code deny rules, and this worker would run Codex: add --engine claude")
    if codex_home is not None and not (codex_home / "auth.json").exists():
        raise UsageError(
            f"{me.handle}'s workers run Codex, and its home has no login yet. The owner logs in once, its own login: "
            f"CODEX_HOME={shlex.quote(str(codex_home))} codex login"
        )
    if codex_home is not None and config.worker_host and not args.local:
        print(f"starting {name!r} on this Mac: Codex workers run only here")
    elif config.worker_host and not args.local:
        down = find_down_worker_host(config, now_ms())
        if down is None:
            return _start_host_worker(
                conn, config, me.handle, parent, name, tab_name, model, prompt, cwd, args.model, args.deny
            )
        print(f"starting {name!r} on this Mac: {down}")
    # Claude's trust record is the owner's list of trusted folders, for Codex workers too: their launcher trusts cwd.
    if marked := ensure_worker_folder_trusted(cwd, config.worker_trust_roots):
        print(marked)
    brief = state_dir() / "worker-briefs" / f"{uuid.uuid4().hex}.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text(build_worker_brief(conn, config, prompt, f"bridge send {me.handle}", engine=engine_model))
    first_prompt = f"Your brief is in {brief}. Read it and do it."
    if codex_home is not None:
        launcher = write_worker_launcher(state_dir() / "worker-launchers", codex_home, effort)
        command = "zsh -lc " + shlex.quote(shlex.join([str(launcher), first_prompt]))
    else:
        command = "zsh -lc " + shlex.quote(
            build_worker_claude_command(
                cwd, first_prompt, model, config.worker_denied_mcp_servers, [*config.worker_denied_tools, *args.deny]
            )
        )
    busy = count_busy_agents(conn)
    if config.laptop_agent_cap and busy >= config.laptop_agent_cap:
        launch = {"parent": parent, "name": tab_name, "cwd": str(cwd), "command": command, "requested_by": me.handle}
        place = queue_worker_launch(launch)
        print(
            f"queued {name!r} (place {place}): {busy} agents are working, the laptop cap is "
            f"{config.laptop_agent_cap}. bridge starts it when a slot frees and tells you."
        )
        return 0
    session_id = start_worker_tab(conn, config, parent, tab_name, cwd, command)
    print(f"tab {session_id}: {tab_name} ({engine_model})")
    if codex_home is not None:
        return _await_host_worker_start(conn, config, session_id, codex=True)
    return _await_worker_start(config, session_id)


def find_worker_codex_home(conn: sqlite3.Connection, config: Config, me: Party) -> Path | None:
    """Only while the lead runs Codex itself, so moving its tab back to Claude moves its workers back too."""
    home = config.worker_codex_homes.get(me.handle)
    if not home:
        return None
    row = conn.execute(
        "SELECT agent FROM instances WHERE conversation_id = ? AND ended_at IS NULL"
        " ORDER BY proc_start_ms DESC LIMIT 1",
        (me.conversation_id,),
    ).fetchone()
    return Path(home).expanduser() if row is not None and row["agent"] == CODEX else None


def find_down_worker_host(config: Config, now: int) -> str | None:
    """Why worker_host cannot run Claude now, by its watcher; None when it can or nothing watches it. A stale or
    missing status says nothing about the host, so only a failed one keeps workers here."""
    watcher = next((w for w in config.watchers if w.name == config.worker_host_watcher), None)
    if not config.worker_host_watcher or watcher is None:
        return None
    shown = read_watcher(watcher, now)
    if shown["state"] != "failed":
        return None
    return f"{shown['name']} reads failed: {shown['summary'] or 'no summary'}"


def build_worker_brief(
    conn: sqlite3.Connection,
    config: Config,
    prompt: str,
    report_command: str,
    where: str = "",
    engine: str = "",
    codex_runs_here: bool = True,
) -> str:
    report = f'Report to the lead that started you when done or stuck: {report_command} "…"'
    rules = map_names_to_brief_rules(list_internal_names(conn, config), config)
    constitution = CONSTITUTION_PATH.read_text(encoding="utf-8").strip()
    place = f"{where}\n" if where else ""
    place += f"Your engine and model: {engine}. Say it in your report.\n" if engine else ""
    codex = f"{WORKER_CODEX_RULE}\n" if codex_runs_here else ""
    return (
        f"{constitution}\n\n{place}# Your task\n\n{prompt.strip()}\n\n{rules}\n"
        f"{WORKER_PAGES_RULE}\n{WORKER_SIZES_RULE}\n{codex}{WORKER_REVIEW_ROUNDS_RULE}\n{WORKER_PAST_WORK_RULE}\n"
        f"{WORKER_STAGING_RULE}\n{WORKER_PR_RULE}\n{BRIDGE_RULE.format(owner=config.owner_name)}\n\n{report}\n"
    )


def _start_host_worker(
    conn: sqlite3.Connection,
    config: Config,
    lead: str,
    parent: str,
    name: str,
    tab_name: str,
    model: str,
    prompt: str,
    cwd: Path,
    model_alias: str,
    denied_tools: Sequence[str] = (),
) -> int:
    """Claude runs on the host in tmux; the tab here only reattaches, so closing it or a lost link never ends it."""
    remote = find_remote(config, config.worker_host)
    remote_cwd = map_cwd_to_host_path(cwd, dict(config.worker_path_map))
    if remote_cwd is None:
        raise UsageError(
            f"{cwd} has no worker_path_map entry for {remote.name}: add the checkout to worker_path_map in the bridge "
            "config, or run this worker on the Mac with --local"
        )
    worker = make_worker_name(name)
    token = new_token()
    mapped_root = find_mapped_root(remote_cwd, dict(config.worker_path_map)) or remote_cwd
    note = build_host_brief_note(config, remote.name, worker, lead, mapped_root)
    # A host whose overlay says Codex cannot run there gets no Codex rule; its note says to ask the lead instead.
    codex_runs_here = not read_overlay(config, "host-worker-codex")
    brief = build_worker_brief(
        conn, config, prompt, f"gbridge send {lead}", note, f"claude, {model_alias}", codex_runs_here=codex_runs_here
    )
    # Its deny rules go in its Claude flags, not settings.json: the resume line keeps the flags, so a reopen keeps them.
    deny_flags = [shlex.quote(f"--disallowedTools={rule}") for rule in denied_tools]
    record = HostWorker(
        worker=worker, name=tab_name, host=remote.name, ssh=remote.ssh, cwd=str(cwd), remote_cwd=remote_cwd,
        remote_dir="", lead=lead, parent=parent, token_sha256=hash_token(token), created_at=now_ms(),
        model_flags=" ".join([read_local_model_flags(model_override=model), *deny_flags]),
    )  # fmt: skip
    session_id = _launch_host_worker(
        conn, config, remote, record, {"token": token, "cwd": remote_cwd, "brief": brief, "mapped_root": mapped_root}
    )
    print(f"tab {session_id}: {tab_name} (claude, {model_alias}, on {remote.name}, tmux -L gbridge session {worker})")
    return _await_host_worker_start(conn, config, session_id)


def _reopen_host_worker(
    conn: sqlite3.Connection,
    config: Config,
    lead: str,
    parent: str,
    closed: ClosedWorker,
    resume: HostResume,
    remote: Remote,
) -> str:
    """As a fresh one, gbridge and all, under its old name: its worktree path is where Claude finds the conversation,
    and a close then removes that worktree as for any worker."""
    token = new_token()
    record = HostWorker(
        worker=resume.worker, name=closed.tab_name, host=remote.name, ssh=remote.ssh, cwd=str(Path.home()),
        remote_cwd=resume.remote_cwd, remote_dir="", lead=lead, parent=parent, token_sha256=hash_token(token),
        created_at=now_ms(),
        model_flags=resume.model_flags or read_local_model_flags(model_override=config.worker_model),
    )  # fmt: skip
    mapped_root = find_mapped_root(resume.remote_checkout, dict(config.worker_path_map)) or resume.remote_checkout
    payload = {
        "token": token, "cwd": resume.remote_cwd, "checkout": resume.remote_checkout, "mapped_root": mapped_root,
        "resume": closed.conversation_id,
    }  # fmt: skip
    return _launch_host_worker(conn, config, remote, record, payload)


def _launch_host_worker(
    conn: sqlite3.Connection, config: Config, remote: Remote, record: HostWorker, payload: dict[str, Any]
) -> str:
    # Written first: the worker's first hook may come as soon as its Claude starts.
    write_record(record)
    if payload.get("resume"):
        # bind_conversation gives a worker only conversations bridge has never seen; this one was its own.
        append_conversation(record.worker, str(payload["resume"]))
    rule_files, rule_notes = read_host_rule_files(config)
    launched = run_on_host(
        remote,
        {
            "op": "launch", "worker": record.worker, "gbridge": read_gbridge_source(),
            "claude_flags": f"{WORKER_CLAUDE_FLAGS} {record.model_flags}",
            "disabled_plugins": [*WORKER_DISABLED_PLUGINS, *config.host_worker_disabled_plugins],
            "denied_mcp_servers": list(config.worker_denied_mcp_servers),
            "denied_tools": list(config.worker_denied_tools),
            "globs": list_guard_globs(config.secret_dirs), "rule_files": rule_files, **payload,
        },
    )  # fmt: skip
    if not launched.get("ok"):
        if launched.get("unknown"):
            _abandon_host_worker(remote, record, str(launched.get("error")))
        delete_record(record.worker)
        raise UsageError(f"could not start {record.worker} on {remote.name}: {launched.get('error')}")
    record = replace(
        record,
        remote_dir=str(launched["dir"]),
        remote_cwd=str(launched.get("cwd") or record.remote_cwd),
        remote_checkout=str(launched.get("checkout") or ""),
        remote_worktree=str(launched.get("worktree") or ""),
    )
    write_record(record)
    for note in rule_notes:
        print(f"rule files for {remote.name}: {note}")
    if launched.get("updated"):
        print(f"on {remote.name}: updated {', '.join(map(str, cast(list[object], launched['updated'])))}")
    if launched.get("warning"):
        print(f"on {remote.name}: {launched['warning']}")
    try:
        return start_worker_tab(
            conn, config, record.parent, record.name, Path(record.cwd), build_tab_command(record.worker)
        )
    except UsageError as exc:
        _abandon_host_worker(remote, record, str(exc))
        delete_record(record.worker)
        raise


def _abandon_host_worker(remote: Remote, record: HostWorker, why: str) -> None:
    """Its record goes only once the host confirms nothing is left: it alone reaches and authenticates the worker."""
    removed = run_on_host(remote, {"op": "remove", "worker": record.worker})
    if not removed.get("ok"):
        raise UsageError(
            f"{why}; and {record.worker} may still run on {remote.name} ({removed.get('error')}). Its record is kept: "
            f"guild worker attach {record.worker} opens it, guild worker close then ends it."
        )


def _await_host_worker_start(
    conn: sqlite3.Connection, config: Config, session_id: str, resumed: bool = False, codex: bool = False
) -> int:
    """agterm sees only ssh in the tab, and gives a Codex tab no status, so the worker's own hooks say when it works on
    the brief; a resumed one waits idle for a prompt, so its first hook is the sign."""
    # A Codex instance has no kind: that comes from Claude's session file.
    which = "i.agent = 'codex'" if codex else "i.kind LIKE 'host:%'"
    deadline = time.monotonic() + HOST_WORKER_START_WAIT_S
    while time.monotonic() < deadline:
        row = conn.execute(
            f"""
            SELECT i.status FROM instances i JOIN surfaces s ON s.surface = i.surface
            WHERE s.agterm_session = ? AND i.ended_at IS NULL AND {which}
            ORDER BY i.first_seen_at DESC LIMIT 1
            """,
            (session_id,),
        ).fetchone()
        if row is not None and (resumed or row["status"] == "active"):
            print("resumed" if resumed else "started")
            return 0
        time.sleep(2)
    word = "resumed" if resumed else "started"
    print(f"NOT {word}. Look: agtermctl session text --target {session_id}\n{read_screen_tail(config, session_id)}")
    return 1


def build_worker_claude_command(
    cwd: Path,
    first_prompt: str,
    model: str = "",
    denied_mcp_servers: Sequence[str] = (),
    denied_tools: Sequence[str] = (),
) -> str:
    settings = write_worker_settings_file(map_cwd_to_worker_settings(cwd, denied_mcp_servers, denied_tools))
    flags = f"{WORKER_CLAUDE_FLAGS} --model {shlex.quote(model)}" if model else WORKER_CLAUDE_FLAGS
    return f"{shlex.quote(claude_command())} {flags} --settings {shlex.quote(settings)} {shlex.quote(first_prompt)}"


def write_worker_settings_file(settings_json: str) -> str:
    """Inline, many skill switches pass agterm's 1024-byte limit on a restore pin; named by content, so a rewrite is
    harmless and workers with equal settings share one file."""
    digest = hashlib.sha256(settings_json.encode()).hexdigest()[:16]
    path = state_dir() / "worker-settings" / f"{digest}.json"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(settings_json, encoding="utf-8")
        tmp.replace(path)
    return str(path)


def map_cwd_to_worker_settings(
    cwd: Path, denied_mcp_servers: Sequence[str] = (), denied_tools: Sequence[str] = ()
) -> str:
    """Rejecting the project's .mcp.json servers by name skips their approval dialog and keeps claude.ai connectors."""
    settings: dict[str, Any] = {"enabledPlugins": dict.fromkeys(WORKER_DISABLED_PLUGINS, False)}
    if denied_mcp_servers:
        settings["deniedMcpServers"] = [{"serverName": name} for name in denied_mcp_servers]
    if servers := list_project_mcp_servers(cwd):
        settings["disabledMcpjsonServers"] = servers
    settings.update(read_ancestor_restrictions(cwd))
    if denied_tools:
        deny = settings.setdefault("permissions", {}).setdefault("deny", [])
        deny.extend(tool for tool in denied_tools if tool not in deny)
    return json.dumps(settings, separators=(",", ":"))


def _list_start_and_above(cwd: Path) -> list[Path]:
    """The start directory and every directory above it, the symlink-resolved path too, nearest first."""
    return list(dict.fromkeys([cwd, *cwd.parents, cwd.resolve(), *cwd.resolve().parents]))


def read_ancestor_restrictions(cwd: Path) -> dict[str, Any]:
    """Claude reads a project's .claude/settings.json and settings.local.json only when it starts in that very
    directory, so a worker in a worktree below it would miss them: it gets their skill switches and denied tools,
    and never anything they allow. A nearer directory's switch wins."""
    overrides: dict[str, Any] = {}
    deny: list[str] = []
    for directory in reversed(_list_start_and_above(cwd)):
        for name in ("settings.json", "settings.local.json"):
            try:
                data = json.loads((directory / ".claude" / name).read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            found = cast(dict[str, Any], data)
            if isinstance(skills := found.get("skillOverrides"), dict):
                overrides.update(cast(dict[str, Any], skills))
            permissions = found.get("permissions")
            denied = cast(dict[str, Any], permissions).get("deny") if isinstance(permissions, dict) else None
            if isinstance(denied, list):
                deny.extend(str(rule) for rule in cast(list[Any], denied) if str(rule) not in deny)
    return {
        **({"skillOverrides": overrides} if overrides else {}),
        **({"permissions": {"deny": deny}} if deny else {}),
    }


def list_project_mcp_servers(cwd: Path) -> list[str]:
    """Claude reads .mcp.json in the start directory and every directory above it, the symlink-resolved path too."""
    names: set[str] = set()
    for directory in _list_start_and_above(cwd):
        try:
            data = json.loads((directory / ".mcp.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        servers = cast(dict[str, Any], data).get("mcpServers") if isinstance(data, dict) else None
        if isinstance(servers, dict):
            names.update(str(name) for name in cast(dict[str, Any], servers))
    return sorted(names)


def _await_worker_start(config: Config, session_id: str) -> int:
    """It has started once it works on the brief; a dialog here would otherwise stay unseen."""
    deadline = time.monotonic() + WORKER_START_WAIT_S
    while time.monotonic() < deadline:
        tree = read_tree(config)
        tabs = [
            t for w in cast(list[dict[str, Any]], (tree or {}).get("workspaces", [])) for t in w.get("sessions", [])
        ]
        status = next((t.get("status") for t in tabs if t.get("id") == session_id), None)
        if status in ("active", "completed"):
            print("started")
            return 0
        if status == "blocked":
            break
        time.sleep(2)
    print(f"NOT started. Look: agtermctl session text --target {session_id}\n{read_screen_tail(config, session_id)}")
    return 1


def cmd_worker_close(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    parent = os.environ.get("AGTERM_SESSION_ID")
    if not parent:
        raise UsageError("guild worker close runs from an agterm tab")
    me = current_party(conn)
    if is_surface_locked(conn, config, _my_surface(conn)):
        raise UsageError("this tab is locked, and Guild ignores locked tabs")
    mine = find_lead_on_surface(conn, _my_surface(conn))
    to = _read_handover_lead(conn, config, me.handle, mine, str(args.to)) if args.to else None
    tab = _read_child_tab(conn, config, parent, str(args.tab))
    if config.hides(tab.name, tab.workspace_name):
        raise UsageError(f"{tab.name} is locked, and Guild ignores locked tabs")
    if any(find_lead_on_surface(conn, pane) for pane in tab.panes):
        raise UsageError(f"{tab.name} is a team lead: guild lead retire")
    if tab.children:
        raise UsageError(f"{tab.name} has nested tabs that would close with it: {', '.join(tab.children)}")
    sessions = find_tab_sessions(conn, tab)
    host = find_record_by_tab(tab.id)
    work = check_host_work(conn, tab, host) if host else check_background_work(conn, config, tab, sessions)
    for line in work.unknown:
        print(f"not known: {line}", file=sys.stderr)
    # Those checks can take many seconds, and a message may have started a turn meanwhile.
    tab = _read_child_tab(conn, config, parent, tab.id)
    sessions = find_tab_sessions(conn, tab)
    for line in find_undelivered_reports(conn, tab, me.conversation_id):
        print(f"warning: not delivered to you yet: {line}", file=sys.stderr)
    blockers = [*find_mid_turn(tab, sessions), *work.live]
    if blockers and not args.force:
        for line in blockers:
            print(f"refused: {line}", file=sys.stderr)
        print(f"{tab.name} stays open; --force closes it anyway", file=sys.stderr)
        return 1
    for line in blockers:
        print(f"forced past: {line}")
    records = map_host_tab_to_closed_records(host, sessions) if host else map_tab_to_closed_records(tab, sessions)
    if to and not records:
        raise UsageError(f"no conversation is known in {tab.name}, so there is nothing to hand to {to.display_name}")
    if to and host and not all(map_resume_command_to_host_resume(r.resume_command, r.conversation_id) for r in records):
        raise UsageError(f"{tab.name} could not be reopened with gbridge, so it is not handed over; it stays open")
    if to:
        # The checks above reconciled the registry and took seconds: the lead may have stopped meanwhile.
        _read_handover_lead(conn, config, me.handle, mine, to.name)
    with transaction(conn):
        ids = record_closed_workers(conn, records, tab.name, me.handle, parent, mine.name if mine else None, now_ms())
    leftover_processes = [] if host else _find_leftover_processes(tab)
    # Recorded first: a crash between the two leaves an extra line, never a closed tab nobody can resume.
    if run_agterm(config, ["session", "close", "--target", tab.id]) is None:
        # A timeout can lose the answer to a close that happened, and then the record is all that resumes the work.
        after = read_tree(config)
        if after is None:
            print(f"agterm did not answer; {tab.name} may or may not be closed, its record is kept", file=sys.stderr)
            return 1
        if map_tree_to_parent(after, tab.id) is not None:
            with transaction(conn):
                forget_closed_workers(conn, ids)
            print(f"agterm could not close {tab.name}; it stays open", file=sys.stderr)
            return 1
    print(f"closed {tab.name}")
    for line in stop_processes(leftover_processes):
        print(line)
    started_at = None if host else find_tab_start_ms(conn, tab)
    if started_at is not None:
        commands = read_commands_since(find_tab_transcripts(conn, tab), started_at, now_ms())
        stopped, notes = shutdown_simulators(commands, started_at, now_ms())
        for line in stopped:
            print(line)
        for line in notes:
            print(line, file=sys.stderr)
    removed: dict[str, Any] = {}
    if host:
        removed = run_on_host(Remote(name=host.host, ssh=host.ssh), {"op": "remove", "worker": host.worker})
        if removed.get("ok"):
            delete_record(host.worker)
            print(f"ended tmux session {host.worker} on {host.host} and removed {host.remote_dir}")
            if removed.get("warning"):
                print(f"on {host.host}, {removed['warning']}")
            if removed.get("kept"):
                print(f"on {host.host}, {removed['kept']}")
            elif host.remote_worktree:
                print(f"removed its worktree {host.remote_worktree}")
        else:
            print(
                f"NOT cleaned up on {host.host}: {removed.get('error')}. Its Claude may still run there; end it with: "
                f"ssh {host.ssh} {shlex.quote(build_host_cleanup_command(host))}",
                file=sys.stderr,
            )
    for closed_id, record in zip(ids, records, strict=True):
        print(f"reopen: guild worker reopen {closed_id}")
        print(f"{BY_HAND} {record.resume_command}")
    if not records:
        print("no conversation was known in that tab, so there is nothing to resume")
    if to and host and not removed.get("ok"):
        # Its host record stays, and reopen refuses a host worker that still has one.
        print(f"NOT handed to {to.display_name}: {tab.name} stays yours until it is cleaned up on {host.host}",
              file=sys.stderr)  # fmt: skip
    elif to:
        with transaction(conn):
            hand_closed_workers_to_lead(conn, [r.conversation_id for r in records], tab.id, to.name)
        _tell_handover_lead(conn, me, mine.display_name if mine else me.handle, to, tab.name, ids, host)
    return 0


def _find_leftover_processes(tab: ChildTab) -> list[StartedProcess]:
    rows = read_process_table()
    if rows is None:
        print("not known: ps failed, so detached processes were not stopped", file=sys.stderr)
        return []
    return find_process_trees(rows, find_detached_processes(rows, tab.id))


def _read_handover_lead(
    conn: sqlite3.Connection, config: Config, my_handle: str, mine: Lead | None, wanted: str
) -> Lead:
    if mine is None and my_handle != config.assistant_handle:
        raise UsageError(f"only a lead or {config.assistant_handle} hands a worker to another lead")
    lead = get_lead(conn, wanted)
    if lead.retired_at is not None:
        raise LeadError(f"{lead.display_name} is retired")
    if mine is not None and mine.name == lead.name:
        raise UsageError(f"you are {lead.display_name}: guild worker close without --to")
    if find_live_lead(conn, lead.name) is None:
        raise UsageError(f"{lead.display_name} is not running, so it could not reopen the worker")
    if is_surface_locked(conn, config, lead.surface):
        raise UsageError(f"{lead.display_name}'s tab is locked, and Guild ignores locked tabs")
    return lead


def _tell_handover_lead(
    conn: sqlite3.Connection, me: Party, old_lead: str, to: Lead, tab_name: str, ids: list[int], host: HostWorker | None
) -> None:
    reopen = " and ".join(f"'guild worker reopen {closed_id}'" for closed_id in ids)
    body = (
        f"{old_lead} handed you worker {tab_name}: run {reopen} from your tab; it comes back with its whole "
        "conversation"
    )
    if host:
        body += f". It ran on {host.host}: the reopen brings its worktree there back at its old path"
    try:
        with transaction(conn):
            recipient = resolve_handle(conn, to.name)
            send_message(conn, me, [recipient], "info", body, now_ms())
    except (AddressError, MessageStateError) as exc:
        print(
            f"warning: {tab_name} is {to.display_name}'s now, but {to.display_name} was not told: {exc}",
            file=sys.stderr,
        )
        return
    print(f"handed to {to.display_name}, who was told how to reopen it")
    nudge_recipients([recipient])


def _read_child_tab(conn: sqlite3.Connection, config: Config, parent: str, wanted: str) -> ChildTab:
    reconcile(conn, config, now_ms())
    tree = read_tree(config)
    if tree is None:
        raise UsageError("agterm is not reachable, so the tab cannot be checked")
    try:
        return map_tree_to_child_tab(tree, parent, wanted)
    except UsageError:
        # `bridge sessions` names a worker by its handle and pane id; the tree knows only its tab id and title.
        row = conn.execute(
            "SELECT agterm_session FROM surfaces WHERE (handle = ?1 OR surface = ?1) AND agterm_session IS NOT NULL",
            (wanted,),
        ).fetchone()
        if row is None or row["agterm_session"] == wanted:
            raise
        return map_tree_to_child_tab(tree, parent, str(row["agterm_session"]))


def cmd_worker_attach(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    parent = os.environ.get("AGTERM_SESSION_ID")
    if not parent:
        raise UsageError("guild worker attach runs from an agterm tab")
    detached = [r for r in list_records() if not is_tab_loop_running(r)]
    if not args.worker:
        for record in detached:
            print(f"{record.worker}  {record.name}  on {record.host}  (lead {record.lead})")
        if not detached:
            print("every host worker has its tab")
        return 0
    record = read_record(str(args.worker))
    if record is None:
        raise UsageError(f"no host worker {args.worker}")
    if record not in detached:
        raise UsageError(f"{record.worker} is attached in tab {record.tab}")
    state = read_session_state(record)
    if state == "gone":
        raise UsageError(f"{record.worker} has ended on {record.host}")
    session_id = start_worker_tab(
        conn, config, parent, record.name or record.worker, Path(record.cwd), build_tab_command(record.worker)
    )
    print(f"tab {session_id}: {record.name or record.worker} (attached to {record.worker} on {record.host})")
    return 0


def cmd_worker_closed(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    rows = list_closed_workers(conn, int(args.limit))
    if not rows:
        print("no closed workers")
    for row in rows:
        stamp = map_ms_to_local_time(int(row["closed_at"]), "%Y-%m-%d %H:%M")
        print(
            f"{stamp}  {row['tab_name']}  (lead {row['parent_handle']})\n  guild worker reopen {row['id']}\n"
            f"  {BY_HAND} {row['resume_command']}"
        )
    return 0


@_resets_tool_calls_since_worker
def cmd_worker_reopen(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    parent = os.environ.get("AGTERM_SESSION_ID")
    if not parent:
        raise UsageError("guild worker reopen runs from an agterm tab")
    me = current_party(conn)
    if is_surface_locked(conn, config, _my_surface(conn)):
        raise UsageError("this tab is locked, and Guild ignores locked tabs")
    closed = find_closed_worker(conn, str(args.worker))
    closed = replace(closed, resume_command=map_resume_command_to_current_model(closed.resume_command))
    if me.handle != config.assistant_handle and not is_lead_of_closed(conn, closed, parent, me.conversation_id):
        raise UsageError(f"only its lead {closed.parent_handle} or {config.assistant_handle} reopens {closed.tab_name}")
    if CODEX_UNPINNED_RESUME in closed.resume_command:
        raise UsageError(
            f"{closed.tab_name} ran Codex with no launcher pin, so bridge would not know it reopened. Resume it by "
            f"hand, with no lead and no bridge messages: {closed.resume_command}"
        )
    cwd = map_resume_command_to_cwd(closed.resume_command) or Path.home()
    command = "zsh -lc " + shlex.quote(closed.resume_command)
    with hold_reopen_lock():
        # Under the lock: two closed records may name one host worker, and a reopen writes its record.
        host = _find_host_resume(conn, config, closed) if is_host_resume(closed.resume_command) else None
        if is_reopen_queued(closed.conversation_id):
            raise UsageError(f"{closed.tab_name} is already queued to reopen")
        reconcile(conn, config, now_ms())
        tree = read_tree(config)
        if tree is None:
            raise UsageError("agterm is not reachable, so the worker cannot be reopened")
        for tab_id in find_reopened_tabs(conn, closed.conversation_id):
            if (tab := map_tree_to_tab(tree, tab_id)) is not None:
                raise UsageError(f"{closed.tab_name} is already reopened in tab {tab.name} ({tab.id})")
        strays = _find_stray_tabs(conn, tree, closed)
        live = list_live_workers(conn, tree, parent)
        if len(live) >= WORKER_CAP:
            raise UsageError(map_workers_to_cap_refusal(live, WORKER_CAP, now_ms()))
        for stray in strays:
            _close_stray_tab(conn, config, stray)
        busy = count_busy_agents(conn)
        if not host and config.laptop_agent_cap and busy >= config.laptop_agent_cap:
            launch = {
                "parent": parent, "name": closed.tab_name, "cwd": str(cwd), "command": command,
                "requested_by": me.handle, "reopens": closed.conversation_id,
            }  # fmt: skip
            place = queue_worker_launch(launch)
            print(
                f"queued reopening {closed.tab_name!r} (place {place}): {busy} agents are working, the laptop cap is "
                f"{config.laptop_agent_cap}. bridge starts it when a slot frees and tells you."
            )
            return 0
        if host:
            session_id = _reopen_host_worker(conn, config, me.handle, parent, closed, *host)
        else:
            session_id = start_worker_tab(conn, config, parent, closed.tab_name, cwd, command)
        with transaction(conn):
            mark_reopened(conn, closed.conversation_id, session_id, now_ms())
    if host:
        resume, remote = host
        print(f"tab {session_id}: {closed.tab_name} (Claude on {remote.name}, tmux -L gbridge session {resume.worker})")
        return _await_host_worker_start(conn, config, session_id, resumed=True)
    print(f"tab {session_id}: {closed.tab_name}")
    return _await_reopened(conn, config, session_id, closed)


def _find_host_resume(conn: sqlite3.Connection, config: Config, closed: ClosedWorker) -> tuple[HostResume, Remote]:
    resume = map_resume_command_to_host_resume(closed.resume_command, closed.conversation_id)
    if resume is None:
        raise UsageError(
            f"{closed.tab_name} ran in its host's shared checkout, before host workers had a worktree of their own, so "
            f"it cannot come back with gbridge. Resume it by hand, with no lead and no bridge messages: "
            f"{closed.resume_command}"
        )
    remote = next((r for r in config.remotes if resume.ssh in r.host_names()), None)
    if remote is None:
        raise UsageError(f"{resume.ssh} is not a [[remotes]] host in the bridge config, so {closed.tab_name} cannot "
                         "be reopened with gbridge")  # fmt: skip
    ran = conn.execute(
        "SELECT 1 FROM instances WHERE conversation_id = ? AND kind = ? LIMIT 1",
        (closed.conversation_id, f"{HOST_KIND_PREFIX}{remote.name}"),
    ).fetchone()
    if ran is None:
        # Its new token is given the conversation: only one that ran on that host may be, never a Mac session's.
        raise UsageError(f"{closed.tab_name}'s conversation never ran on {remote.name}, so it is not reopened there")
    if read_record(resume.worker) is not None:
        raise UsageError(
            f"{resume.worker} still has its host worker record: guild worker attach {resume.worker} opens it, "
            "guild worker close then ends it"
        )
    return resume, remote


def _find_stray_tabs(conn: sqlite3.Connection, tree: dict[str, object], closed: ClosedWorker) -> list[ChildTab]:
    """Tabs outside any tree that run the worker's conversation, to close; a run anywhere else refuses."""
    strays: list[ChildTab] = []
    for run in find_conversation_runs(conn, closed.conversation_id):
        tab = map_tree_to_tab(tree, run.agterm_session) if run.agterm_session else None
        if tab is None:
            raise UsageError(f"{closed.tab_name}'s conversation already runs outside agterm (pid {run.pid})")
        if tab.parent:
            raise UsageError(f"{closed.tab_name}'s conversation already runs in tab {tab.name} ({tab.id})")
        strays.append(tab)
    return strays


def _close_stray_tab(conn: sqlite3.Connection, config: Config, tab: ChildTab) -> None:
    """Resumed by hand, it runs outside its lead's tree; it moves only while idle, as its tab closes."""
    _check_stray_tab_may_close(config, tab)
    work = check_background_work(conn, config, tab, find_tab_sessions(conn, tab))
    for line in work.unknown:
        print(f"not known: {line}", file=sys.stderr)
    # Those checks can take many seconds: a turn, a nested tab or a parent may have come meanwhile.
    reconcile(conn, config, now_ms())
    tree = read_tree(config)
    fresh = map_tree_to_tab(tree, tab.id) if tree else None
    if fresh is None:
        raise UsageError(f"{tab.name} ({tab.id}), where it runs outside your tree, could not be read again")
    _check_stray_tab_may_close(config, fresh)
    mid_turn = find_mid_turn(fresh, find_tab_sessions(conn, fresh))
    blockers = [*mid_turn, *work.live, *map_detached_processes_to_work(work.detached)]
    if blockers:
        raise UsageError(f"it runs in {tab.name} ({tab.id}), outside your tree: {'; '.join(blockers)}. "
                         "Reopen it when it is idle")  # fmt: skip
    if run_agterm(config, ["session", "close", "--target", tab.id]) is None:
        after = read_tree(config)
        if after is None or map_tree_to_tab(after, tab.id) is not None:
            raise UsageError(f"agterm could not close {tab.name} ({tab.id}), where it runs outside your tree")
    print(f"closed {tab.name} ({tab.id}), where it ran outside your tree")


def _check_stray_tab_may_close(config: Config, tab: ChildTab) -> None:
    if config.hides(tab.name, tab.workspace_name):
        raise UsageError(f"it runs in {tab.name}, which is locked, and Guild ignores locked tabs")
    if tab.children:
        raise UsageError(f"it runs in {tab.name}, which has nested tabs that would close with it")
    if tab.parent:
        raise UsageError(f"it runs in {tab.name} ({tab.id}), which is now nested under another tab")


def _await_reopened(conn: sqlite3.Connection, config: Config, session_id: str, closed: ClosedWorker) -> int:
    """A resumed worker waits idle for a prompt, so its conversation turning up in the tab is the sign."""
    deadline = time.monotonic() + WORKER_START_WAIT_S
    while time.monotonic() < deadline:
        if find_conversation_tab(conn, closed.conversation_id) == session_id:
            print("resumed")
            return 0
        tree = read_tree(config)
        tab = map_tree_to_tab(tree, session_id) if tree else None
        if tree is not None and tab is None:
            # The tab closes when its command exits, so the resume failed; the record is closed again.
            with transaction(conn):
                unmark_reopened(conn, closed.conversation_id, session_id)
            print(f"NOT resumed: the tab closed, so its resume command exited. guild worker reopen {closed.id} "
                  "tries again.")  # fmt: skip
            return 1
        if tab is not None and tab.status in ("active", "completed"):
            print("resumed")
            return 0
        if tab is not None and tab.status == "blocked":
            break
        time.sleep(2)
    print(f"NOT resumed. Look: agtermctl session text --target {session_id}\n{read_screen_tail(config, session_id)}")
    return 1


# An answer that only says the card was taken back is the relayer's own word, never the owner's.
_WITHDRAWAL_RE = re.compile(r"\s*(?:withdrawn|obsolete|retracted)\b", re.I)


def cmd_answer(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    if me.handle != config.assistant_handle:
        raise UsageError(f"only {config.assistant_handle} relays the user's answers")
    if _WITHDRAWAL_RE.match(str(args.text)):
        raise UsageError(
            f"guild answer records {config.owner_name}'s own answer; to take back a card without one, its author runs "
            f"`bridge post resolve {args.id}`"
        )
    try:
        with transaction(conn):
            result = answer_post(
                conn, int(args.id), str(args.text), config.user_alias or "user", now_ms(), relayed_by=me
            )
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    nudge_recipients(result.recipients)
    spawn_when_ripe(conn, config, result.message_id, result.recipients)
    print(f"answered #{args.id}; typing it into {', '.join(r.handle for r in result.recipients) or 'nobody'}")
    return 0


def cmd_comment_small(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    with transaction(conn):
        ref, comment_id = map_arg_to_comment_key(conn, str(args.comment))
        record_small_call(conn, ref, comment_id, str(args.did), me, now_ms())
    print(f"{comment_id} on {ref}: small, handled; the page shows {config.owner_name} what you did")
    return 0


def cmd_comment_draft(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    try:
        draft = Path(str(args.reply_file)).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"cannot read the reply file: {exc}") from exc
    with transaction(conn):
        ref, comment_id = map_arg_to_comment_key(conn, str(args.comment))
        item_id = record_draft(conn, config, ref, comment_id, draft, str(args.plan), me, now_ms())
    print(
        f"{comment_id} on {ref}: draft #{item_id} waits for {config.owner_name} on the page. Reply and push for it are "
        f"held until {config.owner_name} chooses; the choice and the final text come back to you."
    )
    return 0


def cmd_comment_decision(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    if me.handle != config.assistant_handle:
        raise UsageError(f"only {config.assistant_handle} records the owner's decision on colleague comments")
    with transaction(conn):
        card = load_answered_decision(conn, int(args.decision))
        comments = [map_arg_to_comment_key(conn, str(comment)) for comment in args.comments]
        results = record_decision(conn, card, comments, me, now_ms())
    relayed = f", relayed by {card['answered_by']}" if card["answered_by"] else ""
    print(f"{convert_item_id_to_question_ref(int(card['id']))} {card['text']}\n  answer{relayed}: {card['answer']}")
    for ref, comment_id, status in results:
        done = "decided" if status in (UNDECIDED, SUBSTANTIVE) else f"left as it was: {status}"
        if status == DECIDED:
            earlier = load_colleague_comment(conn, ref, comment_id)["decision_id"]
            done += f" in {convert_item_id_to_question_ref(int(earlier))}"
        print(f"{comment_id} on {ref}: {done}")
    return 0


def cmd_comment_list(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    lead = find_lead_on_surface(conn, _my_surface(conn))
    entries = list_open_calls(conn, config, me, lead.display_name if lead else None, bool(args.all), now_ms())
    if not entries:
        print("no colleague comment waits on a call or on the owner")
    for entry in entries:
        print(map_entry_to_line(entry))
    return 0


def cmd_review_list(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    # Questions only sit between PRs, so without them the PRs keep the page's order.
    view = map_page_to_ranked_page(
        {"needs": []}, map_db_to_reviews(conn, config, now_ms()), load_projects(conn), config.project_short_names
    )
    print(json.dumps(view["reviews"], indent=2, ensure_ascii=False))
    return 0


def cmd_review_sentence(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    with transaction(conn):
        ref = map_arg_to_ref(conn, str(args.pr))
        record_sentence(conn, config, ref, str(args.text), me.handle, now_ms())
    print(f"{ref}: sentence saved")
    return 0


def cmd_review_doc(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    source = Path(str(args.file)).expanduser()
    refusal = map_folder_to_secret_refusal(str(source.parent))
    if refusal:
        raise UsageError(refusal)
    ref = map_arg_to_ref(conn, str(args.pr))
    refuse_stale_doc_head(conn, ref, source)
    dead, probed, cited = find_dead_sandbox_claims(source.read_text(encoding="utf-8", errors="replace"), config)
    if dead:
        unchecked = f" (checked {probed} of {cited} cited sandboxes)" if probed < cited else ""
        raise DocError(
            f"{ref}: the doc cites a sandbox that does not answer: {', '.join(dead)}{unchecked}. "
            "Remove the claim, or bring the sandbox back"
        )
    with transaction(conn):
        page, unchecked = register_doc(conn, config, ref, source, now_ms(), args.no_video)
    print(f"{ref}: document registered")
    for warning in [*unchecked, *warn_lost_fixes(conn, ref, page), *screen_doc_for_warnings(page, config)]:
        print(f"warning: {warning}", file=sys.stderr)
    if config.has_sandbox(ref.removeprefix("pr:").rsplit("#", 1)[0]):
        for warning in find_missing_how_to_test(page.decode("utf-8", "replace")):
            print(f"warning: {warning}", file=sys.stderr)
    row = conn.execute("SELECT * FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    if row is not None and config.required_reviews and (gap := map_row_to_reviews_gap(row, config)):
        print(
            f"warning: {ref} stays out of {config.owner_name}'s queue: {gap}; name each review that ran in the "
            "Checks list and register again",
            file=sys.stderr,
        )
    if row is not None and (gap := map_row_to_video_gap(row, config)):
        print(
            f"warning: {ref} stays out of {config.owner_name}'s queue: {gap}; register again with the video in the "
            "page, or with --no-video '<reason>'",
            file=sys.stderr,
        )
    rendered, skipped = check_review_doc(page)
    for warning in rendered:
        print(f"warning: {warning}", file=sys.stderr)
    if skipped:
        print(f"note: {skipped}", file=sys.stderr)
    return 0


def cmd_review_published(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    if not str(args.link).startswith("https://"):
        raise UsageError("the link is the https:// permalink of the post")
    with transaction(conn):
        ref = map_arg_to_ref(conn, str(args.pr))
        record_published_elsewhere(conn, config, ref, str(args.link), now_ms(), args.decision)
    print(f"{ref}: published, and it will not be posted again")
    if args.decision is not None:
        print(f"{config.owner_name}'s answer on Q#{args.decision} counts as their Publish")
    return 0


def cmd_digest(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    print(build_digest(conn, config, now_ms()))
    return 0


def cmd_review_ready(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    print(
        f"guild review ready is retired: a draft waits for {config.owner_name} only once GitHub says it is ready. "
        f"When it is, run gh pr ready {args.pr}; if it is not, say why on the board.",
        file=sys.stderr,
    )
    return 2


def cmd_review_hold(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    ref = map_arg_to_ref(conn, str(args.pr))
    me = _check_may_hold(conn, config, ref)
    with transaction(conn):
        record_hold(conn, config, ref, str(args.why), me, now_ms(), str(args.breaks))
    print(
        f"{ref}: held for {config.owner_name}'s review; its merge and pushes to it are refused until "
        f"{config.owner_name} comments or reviews on GitHub or publishes it after the hold, or guild review unhold "
        f"{args.pr}"
    )
    return 0


def cmd_review_unhold(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    ref = map_arg_to_ref(conn, str(args.pr))
    _check_may_hold(conn, config, ref)
    with transaction(conn):
        record_unhold(conn, config, ref)
    print(f"{ref}: no longer held; the usual merge rule applies")
    return 0


def cmd_review_waive(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    ref = map_arg_to_ref(conn, str(args.pr))
    me = _check_may_hold(conn, config, ref)
    try:
        with transaction(conn):
            answer = record_approval_waiver(conn, ref, int(args.decision), me, now_ms())
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    print(
        f"{ref}: approval waived by {config.owner_name}'s decision #{args.decision} (answer: {answer!r}); every other "
        "merge condition still applies. Take it back: guild review unwaive " + str(args.pr)
    )
    return 0


def cmd_review_hand_over(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    ref = map_arg_to_ref(conn, str(args.pr))
    me = _check_may_hold(conn, config, ref)
    try:
        with transaction(conn):
            answer = record_hand_over(conn, ref, str(args.to), int(args.decision), me, now_ms())
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    print(
        f"{ref}: handed over to {args.to} by {config.owner_name}'s decision #{args.decision} (answer: {answer!r}); the "
        f"page lists it under Handed over. Take it back: guild review take-back {args.pr}"
    )
    return 0


def cmd_review_take_back(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    ref = map_arg_to_ref(conn, str(args.pr))
    _check_may_hold(conn, config, ref)
    try:
        with transaction(conn):
            clear_hand_over(conn, ref)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    print(f"{ref}: taken back; it is in the queue again")
    return 0


def cmd_review_unwaive(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    ref = map_arg_to_ref(conn, str(args.pr))
    _check_may_hold(conn, config, ref)
    with transaction(conn):
        clear_approval_waiver(conn, ref)
    print(f"{ref}: the waiver is gone; it needs a GitHub approval again")
    return 0


def cmd_review_force_approve(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    if me.handle != config.assistant_handle:
        raise UsageError(f"force-approve is {config.assistant_handle}'s: ask {config.assistant_handle} to run it")
    owner_said = str(args.owner_said).strip()
    if not owner_said:
        raise UsageError(f"--owner-said needs {config.owner_name}'s own words ordering this approval")
    ref = map_arg_to_ref(conn, str(args.pr))
    approval = force_approve(conn, config, ref, owner_said, me.handle)
    print(f"{ref}: {approval.login} approved head {approval.head_oid} on {config.owner_name}'s order\n{approval.url}")
    print("nothing was merged; merging still follows the usual rule")
    if approval.head_after is None:
        print("warning: the head could not be read again; check that no commit arrived meanwhile", file=sys.stderr)
    elif approval.head_after != approval.head_oid:
        print(f"warning: the head moved to {approval.head_after}; the approval is of the older one", file=sys.stderr)
    if approval.login.casefold() not in {login.casefold() for login in config.review_bot_logins}:
        print(f"warning: {approval.login} is not in review_bot_logins", file=sys.stderr)
    return 0


def _check_may_hold(conn: sqlite3.Connection, config: Config, ref: str) -> str:
    """The handle of the PR's lead or the assistant; anyone else is refused."""
    me = current_party(conn)
    if me.handle == config.assistant_handle:
        return me.handle
    surface = _my_surface(conn)
    lead = find_lead_on_surface(conn, surface)
    row = conn.execute("SELECT repo, head FROM review_prs WHERE ref = ?", (ref,)).fetchone()
    owner = find_owner(conn, config, ref, str(row["repo"]), str(row["head"]))
    whose = owner.lead if owner and owner.lead else None
    if (
        lead is None
        or is_surface_locked(conn, config, surface)
        or (whose or "").casefold() != lead.display_name.casefold()
    ):
        known = f"it is {whose}'s" if whose else "no lead owns it yet (claim it, or name it in guild work set)"
        raise UsageError(f"only the PR's lead or {config.assistant_handle} holds it; {known}")
    return me.handle


def cmd_review_repost(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    with transaction(conn):
        ref = map_arg_to_ref(conn, str(args.pr))
        reopen_unsent_post(conn, ref)
    print(f"{ref}: the post goes out again at the next round")
    return 0


def cmd_dream(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    if args.wait_all:
        # The night word runs this form; a detached or one-by-one dream can be a daytime test.
        with transaction(conn):
            record_owner_off(conn, "guild dream --wait-all", now_ms())
    dreamers = resolve_dreamers(conn, config, [str(n) for n in args.leads])
    if not dreamers:
        print("no lead to dream: name one, or set dream_leads in the config")
        return 0
    if args.wait_all:
        # The night runs detached even here: should this wait be killed, the dreams and the summary still finish.
        started, night = time.monotonic(), new_night_id()
        spawn_night(night, [d.handle for d in dreamers]).wait()
        lost = "the night ended without its log line"
        runs = [read_night_run(d, night) or NightRun(d, FAILED, lost, 0.0, None) for d in dreamers]
        for run in runs:
            tokens = f"{run.tokens:,} tokens" if run.tokens is not None else "tokens unknown"
            why = f" ({run.why})" if run.why and run.outcome != OK else ""
            print(f"{run.dreamer.display}: {run.outcome}, {run.seconds:.0f} s, {tokens}{why}")
        total = sum(r.tokens or 0 for r in runs)
        print(f"total: {time.monotonic() - started:.0f} s, {total:,} tokens")
        return 0 if all(r.outcome == OK for r in runs) else 1
    if not args.wait:
        spawn_night(new_night_id(), [d.handle for d in dreamers])
        for dreamer in dreamers:
            print(f"{dreamer.display}: dreaming, detached; outcome in {runs_path(dreamer.directory)}")
        return 0
    failed = 0
    for dreamer in dreamers:
        run = run_dream(conn, config, dreamer.handle)
        failed += run.outcome != OK
        detail = run.why or f"{run.dream_chars} chars, {run.seconds} s"
        print(f"{dreamer.display}: {run.outcome}: {detail}")
    return 1 if failed else 0


def cmd_notes(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    if args.lead:
        if args.write or args.append:
            raise UsageError("a lead writes only its own notes")
        lead = get_lead(conn, str(args.lead))
        directory, owner = lead_dir(lead.name), lead.display_name
    elif is_assistant_surface(conn, config, _my_surface(conn)):
        directory, owner = assistant_dir(), config.assistant_handle
    else:
        lead = _my_lead(conn, config)
        directory, owner = lead_dir(lead.name), lead.display_name
    if args.write and args.append:
        raise UsageError("--write replaces the notes and --append adds to them: give one")
    if args.write or args.append:
        text = sys.stdin.read()
        if args.append:
            if not text.strip():
                raise UsageError("nothing to append: pipe the line in on stdin")
            # A one-line --write replaced whole notes more than once; this keeps them.
            kept = read_notes(directory).rstrip()
            text = (kept + "\n" if kept else "") + text.strip() + "\n"
        write_notes(directory, text)
        print(f"notes saved for {owner}")
        if (size := measure_chars(text.strip())) > NOTES_INJECT_MAX_CHARS:
            print(convert_size_to_notes_warning(size))
        return 0
    text = read_handovers(directory) if args.handovers else read_notes(directory)
    print(text.rstrip() if text.strip() else "(empty)")
    return 0


def cmd_work_set(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = _work_lead(conn, config, args.lead)
    repo = _repo_of_lead(conn, lead)
    refs: list[str] = []
    for text in cast(list[str], args.refs):
        ref = map_text_to_ref(text, issue_prefixes=config.issue_prefixes, default_repo=config.pr_repo_for(repo))
        if ref is None:
            raise UsageError(f"not an issue or PR: {text!r}; use PROJ-12, owner/repo#12 or a URL")
        refs.append(ref)
    with transaction(conn):
        merged = set_lead_work(
            conn, lead.name, str(args.name), list(dict.fromkeys(refs)) if refs else None, now_ms(), args.about
        )
    for name in merged:
        print(f"merged '{name}' into this chunk: one chunk per issue")
    warn_on_taken_issues(conn, config, lead, refs)
    return _print_work(conn, lead)


def cmd_work_done(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = _work_lead(conn, config, args.lead)
    with transaction(conn):
        finish_lead_work(conn, lead.name, str(args.name), now_ms())
    return _print_work(conn, lead)


def cmd_work_list(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    return _print_work(conn, _work_lead(conn, config, args.lead))


def _work_lead(conn: sqlite3.Connection, config: Config, name: str | None) -> Lead:
    if name is None:
        return _my_lead(conn, config)
    if is_surface_locked(conn, config, _my_surface(conn)):
        raise UsageError("this tab is locked, and Guild ignores locked tabs")
    return _active_lead(conn, config, name)


def _repo_of_lead(conn: sqlite3.Connection, lead: Lead) -> str | None:
    row = conn.execute(
        "SELECT repo FROM instances WHERE surface = ? AND ended_at IS NULL ORDER BY proc_start_ms DESC LIMIT 1",
        (lead.surface,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _print_work(conn: sqlite3.Connection, lead: Lead) -> int:
    chunks = list_lead_work(conn, lead.name)
    print(f"{lead.display_name}: {len(chunks)} open" if chunks else f"{lead.display_name}: no work declared")
    for chunk in chunks:
        about = f" — {chunk.about}" if chunk.about else ""
        print(f"  {chunk.name}{about}" + (f"  [{' '.join(chunk.refs)}]" if chunk.refs else ""))
    return 0


def cmd_ack(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = _my_lead(conn, config)
    me = current_party(conn)
    try:
        with transaction(conn):
            message_id = add_ack(conn, me, lead.name, int(args.id), str(args.text), now_ms())
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    print(f"#{message_id} ack on #{args.id}; delivered to nobody")
    return 0


def cmd_priority_set(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    if me.handle != config.assistant_handle:
        raise UsageError(f"only {config.assistant_handle} sets the priority")
    projects = [map_arg_to_project(str(text)) for text in args.projects]
    with transaction(conn):
        store_projects(conn, projects, me.handle, now_ms())
    return cmd_priority_show(args, conn, config)


def cmd_priority_show(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    projects = load_projects(conn)
    if not projects:
        print("no priority set")
    for position, project in enumerate(projects, start=1):
        print(f"{position}. {project.name}: {', '.join(project.issue_keys)}")
    return 0


def cmd_urgent(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    rows = conn.execute(
        """
        SELECT id, created_at, from_conversation, from_handle, kind, text, body, answer, resolved_at, notified_at
        FROM user_items WHERE urgent = 1 AND created_at > ? ORDER BY created_at DESC
        """,
        (now_ms() - int(args.days) * 86_400_000,),
    ).fetchall()
    shown = [row for row in rows if not is_conversation_locked(conn, config, str(row["from_conversation"]))]
    sent_now = [
        row
        for row in conn.execute(
            """
            SELECT m.id, m.created_at, m.from_conversation, m.from_handle, m.body, m.prod_alarm,
                   (SELECT group_concat(handle, ', ') FROM message_recipients WHERE message_id = m.id) AS recipients
            FROM messages m WHERE m.goes_now = 1 AND m.created_at > ? ORDER BY m.created_at DESC
            """,
            (now_ms() - int(args.days) * 86_400_000,),
        )
        if not is_conversation_locked(conn, config, str(row["from_conversation"]))
    ]
    if not shown and not sent_now:
        print(f"no urgent questions or messages sent --now in the last {args.days} days")
    for row in shown:
        stamp = map_ms_to_local_time(int(row["created_at"]))
        closed = f"answered: {row['answer']}" if row["answer"] else "closed" if row["resolved_at"] else "open"
        notified = "notified" if row["notified_at"] else "not notified"
        print(f"#{row['id']} {stamp} {row['from_handle']} ({row['kind']}, {closed}, {notified})\n  {row['text']}")
        if row["body"]:
            print("  " + str(row["body"]).replace("\n", "\n  "))
    for row in sent_now:
        stamp = map_ms_to_local_time(int(row["created_at"]))
        print(f"message #{row['id']} {stamp} {row['from_handle']} → {row['recipients'] or 'nobody'} (sent --now)")
        if row["prod_alarm"]:
            reason = str(row["prod_alarm"])
            labelled = reason.startswith((OWNER_SAID_PREFIX, NO_LEAD_PREFIX))
            print(f"  {reason}" if labelled else f"  prod alarm: {reason}")
        print("  " + str(row["body"]).replace("\n", "\n  "))
    return 0


def cmd_handover(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    lead = get_lead(conn, str(args.lead))
    if lead.retired_at is not None:
        raise LeadError(f"{lead.display_name} is retired")
    me = current_party(conn)
    if is_surface_locked(conn, config, _my_surface(conn)):
        raise UsageError("this tab is locked, and Guild ignores locked tabs")
    text = sys.stdin.read()
    if not text.strip():
        raise UsageError("nothing on stdin to hand over")
    append_handover(lead.name, me.handle, map_ms_to_local_time(now_ms(), "%Y-%m-%d %H:%M"), text)
    print(f"handed over to {lead.display_name}")
    body = f"Handover from {me.handle}: read it with `guild notes --handovers`."
    try:
        with transaction(conn):
            recipient = resolve_handle(conn, lead.name)
            send_message(conn, me, [recipient], "info", body, now_ms())
    except (AddressError, MessageStateError) as exc:
        print(f"warning: the note is saved, but {lead.display_name} was not told: {exc}", file=sys.stderr)
        return 0
    nudge_recipients([recipient])
    return 0


def _my_surface(conn: sqlite3.Connection) -> str | None:
    instance_id = ensure_current_instance(conn)
    row = conn.execute("SELECT surface FROM instances WHERE instance_id = ?", (instance_id,)).fetchone()
    return row["surface"] if row else None


def _my_lead(conn: sqlite3.Connection, config: Config) -> Lead:
    surface = _my_surface(conn)
    lead = find_lead_on_surface(conn, surface)
    if lead is None or is_surface_locked(conn, config, surface):
        raise UsageError("this tab is not a team lead")
    return lead


def _agterm_session_of(conn: sqlite3.Connection, lead: Lead) -> str:
    row = conn.execute("SELECT agterm_session FROM surfaces WHERE surface = ?", (lead.surface,)).fetchone()
    if row is None or not row["agterm_session"]:
        raise LeadError(f"{lead.display_name} has no agterm tab")
    return str(row["agterm_session"])


def _active_lead(conn: sqlite3.Connection, config: Config, name: str) -> Lead:
    lead = get_lead(conn, name)
    if lead.retired_at is not None:
        raise LeadError(f"{lead.display_name} is retired")
    if is_surface_locked(conn, config, lead.surface):
        raise LeadError(f"{lead.display_name}'s tab is locked, and Guild ignores locked tabs")
    return lead


def _sync_terminal(conn: sqlite3.Connection, config: Config, lead: Lead) -> int:
    problems = sync_lead_terminal(conn, config, lead, _agterm_session_of(conn, lead))
    return _report_sync_problems(problems, f"guild lead sync {lead.name}")


def _report_sync_problems(problems: list[str], retry: str) -> int:
    for problem in problems:
        print(f"warning: {problem}", file=sys.stderr)
    if problems:
        print(f"run `{retry}` to try again", file=sys.stderr)
        return 1
    return 0
