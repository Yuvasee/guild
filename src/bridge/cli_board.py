import argparse
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import replace

from bridge.asks import mark_ask_told, send_from_bridge
from bridge.board import (
    BODY_MAX_CHARS,
    DEFAULT_RESPOND_WITHIN_S,
    HINT_SENT,
    MAX_AGENT_HOPS,
    SYSTEM_CONVERSATION,
    AddressError,
    MessageStateError,
    Party,
    Recipient,
    convert_answer_ref_to_item_id,
    convert_item_id_to_answer_ref,
    list_board,
    list_inbox,
    mark_seen_in_inbox,
    resolve_handle,
    respond,
    send_message,
    write_hint,
)
from bridge.claim_check import find_state_claim_problems, map_problems_to_refusal
from bridge.config import Config
from bridge.db import map_ms_to_local_time, now_ms, transaction
from bridge.errors import UsageError
from bridge.feed import (
    ANSWER_KINDS,
    COMMAND_FIELD,
    COMMAND_OPTIONS,
    FEED_KINDS,
    LEAD_TO_WORKER,
    OPEN_KINDS,
    POST_TYPES,
    TO_ASSISTANT,
    TO_LEAD,
    WORKER_REPORT,
    WORKER_TO_WORKER,
    add_post,
    add_reply_to_answer_card,
    build_decision_body,
    check_correction_and_fyi,
    convert_command_to_waiver_text,
    find_card_number_lines,
    find_leads_to_wake,
    find_unlabeled_numbers,
    is_batch_ripe,
    map_arg_to_link,
    post_to_board,
    reject_locked_recipients,
    resolve_tab,
    spawn_typed_delivery,
    withdraw_post,
)
from bridge.identity import current_party, reject_outside_guild
from bridge.leads import find_lead_conversations, find_lead_of, is_conversation_locked, is_lead_tab
from bridge.pages import NO_LINK_FLAG, find_unlinked_page_mention
from bridge.pins import pin_link_once
from bridge.registry import reconcile
from bridge.review_doc_check import (
    find_day_estimates,
    find_unsourced_owner_words,
    map_estimates_to_problem,
    map_owner_words_to_refusal,
)
from bridge.sandbox_card import convert_app_link_to_card_link
from bridge.watcher import (
    find_assistant_recipients,
    find_conversation_tab,
    find_lead_recipients,
    find_own_workers,
    find_tab_parent,
    read_tree,
)

USER_TARGET = "user"
POST_RESOLVE = "resolve"
POST_SKIP = "skip"
NOW_HELP = (
    "send at once instead of with the next batch: only for a prod alarm (--prod-alarm) "
    "or, from the assistant, the owner's word (--owner-said)"
)
PROD_ALARM_HELP = "what is down in prod; --now needs it or --owner-said, and the owner reads it"
OWNER_SAID_HELP = "the assistant only: the owner's own words asking for --now, quoted verbatim; the owner reads it"
OWNER_SAID_PREFIX = "owner said: "
WRITTEN_AT_ENV = "BRIDGE_WRITTEN_AT"
NO_LINK_HELP = "the words page, analysis, explainer, write-up or doc here name no page; post without a --link"


def add_board_commands(sub: "argparse._SubParsersAction[argparse.ArgumentParser]", config: Config) -> None:  # pyright: ignore[reportPrivateUsage]
    p = sub.add_parser("send", help="message other sessions by handle (comma-separated)")
    p.add_argument("to", help="handle[,handle…]")
    p.add_argument("text", help="the message; - reads it from stdin")
    p.add_argument("--request", action="store_true", help="expects a response (ack/reply/done/decline)")
    p.add_argument("--respond-within", type=convert_duration_to_seconds, default=DEFAULT_RESPOND_WITHIN_S)
    p.add_argument("--now", action="store_true", help=NOW_HELP)
    p.add_argument("--prod-alarm", metavar="WHAT_IS_DOWN", help=PROD_ALARM_HELP)
    p.add_argument("--owner-said", metavar="WORDS", help=OWNER_SAID_HELP)
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("reply", help="reply to a message")
    p.add_argument("id", type=int)
    p.add_argument("text", help="the message; - reads it from stdin")
    p.add_argument("--done", action="store_true", help="also close the request")
    p.add_argument("--now", action="store_true", help=NOW_HELP)
    p.add_argument("--prod-alarm", metavar="WHAT_IS_DOWN", help=PROD_ALARM_HELP)
    p.add_argument("--owner-said", metavar="WORDS", help=OWNER_SAID_HELP)
    p.set_defaults(func=cmd_reply)

    for action, text in (
        ("ack", "seen, working on it"),
        ("done", "request handled"),
        ("decline", "will not do it"),
    ):
        p = sub.add_parser(action, help=f"mark message(s): {text}")
        p.add_argument("ids", type=int, nargs="+")
        p.set_defaults(func=cmd_respond, action=action)

    p = sub.add_parser("inbox", help="messages for this session")
    p.add_argument("--all", action="store_true", help="include closed ones")
    p.set_defaults(func=cmd_inbox)

    p = sub.add_parser("show", help="a message with its thread")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser(
        "post",
        help="a post in the user's feed: blocked, decision, done or insight; `post resolve N` withdraws yours; "
        "`post skip WHY` says this turn's reply is no result, to the assistant's Stop check only",
    )
    p.add_argument("kind", choices=[*sorted(FEED_KINDS), POST_RESOLVE, POST_SKIP])
    p.add_argument("title", help="one line; the dashboard shows it first (with resolve: the post's number)")
    p.add_argument("--body", default="", help="details, as Markdown (numbers in a table); '-' reads stdin")
    p.add_argument("--link", action="append", default=[], help="label=https://… (repeatable)")
    p.add_argument("--option", action="append", default=[], help="an answer button (repeatable; blocked/decision)")
    p.add_argument("--what", help="blocked/decision: what is being decided, in plain words; a line of the card")
    p.add_argument("--why", help="blocked/decision: why it is needed now; a line of the card")
    p.add_argument("--cost", action=_CostAction, default=[], help="what the --option before it costs; shown under it")
    p.add_argument("--pick", type=int, help="the answer you recommend, by its number (1 = the first --option)")
    p.add_argument("--pick-why", help="one line: why that answer")
    p.add_argument(
        "--urgent",
        action="store_true",
        help="blocked/decision only, when prod or users are hurting, money is leaking, or a deadline is today",
    )
    p.add_argument(
        "--command",
        default="",
        help="blocked/decision: an exact production command the guard refuses; the card's options become Run it and "
        "Don't run, and the owner choosing Run it lets the asking session run that text once, within 15 minutes",
    )
    p.add_argument("--ask", type=lambda s: int(s.lstrip("#")), metavar="N", help="done/insight: the ask it answers")
    p.add_argument(
        "--pin", action="store_true", help="done/insight: also pin the first --link (an artifact) to the Pinned page"
    )
    p.add_argument(
        "--corrects",
        metavar="A#N",
        help="done/insight: the earlier answer this one corrects; the dashboard marks both and one OK clears both",
    )
    p.add_argument(
        "--fyi", action="store_true", help="done/insight: a status line that needs nothing; one line on the dashboard"
    )
    p.add_argument(NO_LINK_FLAG, action="store_true", help=NO_LINK_HELP)
    p.set_defaults(func=cmd_post)

    aliases = [f"tell-{config.user_alias}"] if config.user_alias else []
    p = sub.add_parser("tell-user", aliases=aliases, help="one line for the user's feed (older form of post)")
    p.add_argument("text")
    severity = p.add_mutually_exclusive_group()
    severity.add_argument("--action", dest="kind", action="store_const", const="decision")
    severity.add_argument("--blocker", dest="kind", action="store_const", const="blocked")
    p.add_argument(NO_LINK_FLAG, action="store_true", help=NO_LINK_HELP)
    p.set_defaults(func=cmd_tell_user, kind="insight")

    p = sub.add_parser("board", help="the team board: post to everyone (no TEXT: read recent posts)")
    p.add_argument("text", nargs="?")
    p.add_argument("--topic", help="a short tag, e.g. a repo or an incident")
    p.add_argument("--type", choices=POST_TYPES, help="what kind of post this is")
    p.add_argument("--thread", help="an issue or PR id; posts with the same id form a thread")
    p.add_argument("--link", help="the PR, issue or doc this post points to")
    p.add_argument("--now", action="store_true", help=NOW_HELP)
    p.add_argument("--prod-alarm", metavar="WHAT_IS_DOWN", help=PROD_ALARM_HELP)
    p.add_argument("--owner-said", metavar="WORDS", help=OWNER_SAID_HELP)
    p.set_defaults(func=cmd_board)


class _CostAction(argparse.Action):
    """Pairs each --cost with the --option given just before it."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[object] | None,
        option_string: str | None = None,
    ) -> None:
        options: list[str] = list(getattr(namespace, "option", None) or [])
        costs: list[str | None] = list(getattr(namespace, self.dest, None) or [])
        if not options:
            parser.error("--cost follows the --option it prices")
        costs += [None] * (len(options) - len(costs))
        if costs[-1] is not None:
            parser.error("one --cost per --option")
        costs[-1] = str(values)
        setattr(namespace, self.dest, costs)


def read_now_reason(args: argparse.Namespace, config: Config, me: Party) -> str | None:
    """An agent sends --now only with a prod alarm or the owner's quoted word; the dashboard skips this."""
    alarm = str(args.prod_alarm or "").strip()
    owner_said = str(args.owner_said or "").strip()
    if args.now and not alarm and not owner_said:
        owner_path = ', or quote the owner asking for it with --owner-said "<their words>"'
        raise UsageError(
            '--now is for a prod alarm only: say what is down with --prod-alarm "<what is down>"'
            + (owner_path if me.handle == config.assistant_handle else "")
        )
    if (alarm or owner_said) and not args.now:
        raise UsageError("--prod-alarm and --owner-said go with --now")
    if owner_said and me.handle != config.assistant_handle:
        raise UsageError("--owner-said is the assistant's: ask the assistant to send it, or use --prod-alarm")
    if alarm and owner_said:
        raise UsageError("give one reason for --now: --prod-alarm or --owner-said")
    # Stored in the prod_alarm column: one reason per message, and the prefix tells the owner which kind it is.
    return alarm or (OWNER_SAID_PREFIX + owner_said if owner_said else None)


def reject_locked_sender(conn: sqlite3.Connection, config: Config, me: Party) -> None:
    if is_conversation_locked(conn, config, me.conversation_id):
        raise MessageStateError("this tab is locked, and locked tabs are left out of the team")


def read_dash_text(text: str) -> str:
    """'-' reads the message from stdin, as bridge post --body - does."""
    if text != "-":
        return text
    if sys.stdin.isatty():
        raise UsageError("'-' reads the message from stdin, but stdin is a terminal: pipe the text in")
    body = sys.stdin.read().strip()
    if not body:
        raise UsageError("'-' reads the message from stdin, but stdin was empty")
    return body


_KUBE_CONTEXT_RE = re.compile(r"""--(?:kube-)?context[= ]+['"]?([^\s'"$]+)""")


def find_unknown_kube_contexts(command: str) -> list[str]:
    """The --context names a card's command gives that the local kubeconfig lacks; none when kubectl is missing."""
    named = list(dict.fromkeys(_KUBE_CONTEXT_RE.findall(command)))
    if not named or shutil.which("kubectl") is None:
        return []
    try:
        listed = subprocess.run(
            ["kubectl", "config", "get-contexts", "-o", "name"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    known = set(listed.stdout.split())
    return [name for name in named if name not in known] if listed.returncode == 0 else []


def add_written_note(text: str) -> str:
    """Says when a host worker wrote a message that reaches bridge only now."""
    written_at = os.environ.get(WRITTEN_AT_ENV)
    if not written_at:
        return text
    written = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(written_at)))
    return f"[written {written}, saved while this Mac was unreachable] {text}"


def cmd_send(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    reject_outside_guild(conn, config)
    args.text = add_written_note(read_dash_text(str(args.text)))
    me = current_party(conn)
    prod_alarm = read_now_reason(args, config, me)
    handles = [h.strip() for h in str(args.to).split(",") if h.strip()]
    if handles == [USER_TARGET]:
        raise UsageError("use `bridge post` for the user")
    kind = "request" if args.request else "info"
    sync_tabs_on_handle_miss(conn, config, handles)
    at = now_ms()
    try:
        # Resolving inside the transaction means a concurrent /clear cannot strand the message.
        with transaction(conn):
            reject_locked_sender(conn, config, me)
            recipients = [resolve_handle(conn, h) for h in handles]
            reject_locked_recipients(conn, config, recipients)
            if any(r.conversation_id == me.conversation_id for r in recipients):
                raise MessageStateError("you cannot message yourself")
            result = send_message(
                conn,
                me,
                recipients,
                kind,
                str(args.text),
                at,
                int(args.respond_within),
                goes_now=bool(args.now),
                prod_alarm=prod_alarm,
            )
    except (MessageStateError, AddressError) as exc:
        raise UsageError(str(exc)) from exc
    nudge_recipients(recipients)
    print(f"#{result.message_id} {kind} → {', '.join(r.handle for r in recipients)}")
    # A warning, not a refusal: relays of the owner's live words often cite no message id, and refusing them
    # would block a few in every hundred sends.
    if unsourced := find_unsourced_owner_words(str(args.text), config.owner_names):
        print(f"{map_owner_words_to_refusal(unsourced, config.owner_name)} Sent anyway: a warning.", file=sys.stderr)
    print_wake_lines(conn, config, me, result.message_id, recipients)
    return 0


def sync_tabs_on_handle_miss(conn: sqlite3.Connection, config: Config, handles: list[str]) -> None:
    """A tab opened moments ago has no handle until something reconciles, and only a miss pays for asking agterm."""
    try:
        for handle in handles:
            resolve_handle(conn, handle)
    except AddressError:
        reconcile(conn, config, now_ms())


def cmd_reply(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    args.text = add_written_note(read_dash_text(str(args.text)))
    me = current_party(conn)
    prod_alarm = read_now_reason(args, config, me)
    at = now_ms()
    row = conn.execute(
        "SELECT m.from_conversation, m.from_handle FROM messages m WHERE m.id = ?", (int(args.id),)
    ).fetchone()
    if row is None:
        raise UsageError(f"no message #{args.id}")
    try:
        with transaction(conn):
            original_sender = resolve_tab(conn, str(row["from_conversation"]), str(row["from_handle"]))
            if args.done:
                respond(conn, me, int(args.id), "done", at)
            result = send_message(
                conn,
                me,
                [original_sender],
                "reply",
                str(args.text),
                at,
                reply_to=int(args.id),
                goes_now=bool(args.now),
                prod_alarm=prod_alarm,
            )
            add_reply_to_answer_card(conn, result.message_id, at)
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    nudge_recipients([original_sender])
    print(f"#{result.message_id} reply → {original_sender.handle}" + (f" (closed #{args.id})" if args.done else ""))
    print_wake_lines(conn, config, me, result.message_id, result.recipients)
    return 0


def cmd_respond(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    at = now_ms()
    try:
        with transaction(conn):
            for message_id in args.ids:
                respond(conn, me, int(message_id), str(args.action), at)
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    print(f"{args.action}: {' '.join(f'#{i}' for i in args.ids)}")
    return 0


def cmd_inbox(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_party(conn)
    at = now_ms()
    with transaction(conn):
        rows = list_inbox(conn, me.conversation_id, bool(args.all))
        session = conn.execute(
            "SELECT status FROM instances WHERE conversation_id = ? AND ended_at IS NULL"
            " ORDER BY proc_start_ms DESC LIMIT 1",
            (me.conversation_id,),
        ).fetchone()
        # Between turns only a background loop reads it, and such loops drop the text: bridge must still type it in.
        if session is None or session["status"] != "idle":
            mark_seen_in_inbox(conn, me.conversation_id, [int(r["id"]) for r in rows], at)
    if not rows:
        print("inbox empty")
        return 0
    for row in rows:
        print(map_message_to_text(row))
        print()
    print('Respond: bridge ack N | bridge reply N "…" [--done] | bridge done N | bridge decline N')
    return 0


def cmd_show(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    row = conn.execute("SELECT thread_id FROM messages WHERE id = ?", (int(args.id),)).fetchone()
    if row is None:
        raise UsageError(f"no message #{args.id}")
    thread = conn.execute(
        """
        SELECT m.*, group_concat(r.handle, ', ') AS recipients FROM messages m
        LEFT JOIN message_recipients r ON r.message_id = m.id
        WHERE m.thread_id = ? GROUP BY m.id ORDER BY m.id
        """,
        (row["thread_id"],),
    ).fetchall()
    for message in thread:
        print(map_message_to_text(message, show_recipients=True))
        print()
    return 0


_CORRECTION_TITLE_RE = re.compile(r"\s*(?:second\s+)?correction\b", re.I)
CARD_LINE_MAX_CHARS = 160
CARD_LINE_MAX_SENTENCES = 2
_SENTENCE_END_RE = re.compile(r"[.!?](?:\s+|$)")


def find_card_line_problem(words: str | None) -> str | None:
    """A long field with no line break or bullet reads as a wall on the card; length alone is fine (the owner's word:
    it is the layout, not the amount). A nudge, never a refusal."""
    text = str(words or "").strip()
    if "\n" in text:
        return None
    if len(text) > CARD_LINE_MAX_CHARS or len(_SENTENCE_END_RE.findall(text)) > CARD_LINE_MAX_SENTENCES:
        return f"is one block of {len(text)} characters"
    return None


def cmd_post(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    reject_outside_guild(conn, config)
    me = current_party(conn)
    if args.kind == POST_RESOLVE:
        return _withdraw_post(conn, me, str(args.title), config.assistant_handle)
    if args.kind == POST_SKIP:
        with transaction(conn):
            conn.execute(
                "INSERT INTO result_skips (conversation_id, at, reason) VALUES (?, ?, ?)",
                (me.conversation_id, now_ms(), str(args.title)),
            )
        print("skipped: no result post for this turn")
        return 0
    structured = bool(args.what or args.why or args.cost or args.pick is not None or args.pick_why)
    if structured and args.kind not in OPEN_KINDS:
        raise UsageError("--what, --why, --cost and --pick are for blocked and decision posts")
    if args.pin and args.kind not in ANSWER_KINDS:
        raise UsageError("--pin is for done and insight posts")
    if args.pin and not args.link:
        raise UsageError("--pin pins the first --link; give one")
    if (
        args.kind in OPEN_KINDS
        and not (args.body or args.what or args.why)
        and me.conversation_id in find_lead_conversations(conn)
    ):
        raise UsageError("a question from a lead needs --body, or --what and --why: what it is, why now, each cost")
    for flag, words in [
        ("--what", args.what),
        ("--why", args.why),
        ("--pick-why", args.pick_why),
        *(("--cost", c) for c in args.cost),
    ]:
        if problem := find_card_line_problem(words):
            print(
                f"warning: {flag} {problem}; break it into lines or '- ' bullets so the card reads well",
                file=sys.stderr,
            )
    if args.command:
        from bridge.hooks import find_rule_refusal  # the hook module is large; only a card command needs it

        if other_rule := find_rule_refusal(str(args.command), replace(config, prod_kube_contexts=())):
            raise UsageError(f"no approval could run this command, since another rule refuses it: {other_rule}")
        if missing := find_unknown_kube_contexts(str(args.command)):
            raise UsageError(
                f"the command names kubectl context {', '.join(missing)}, which this machine's kubeconfig lacks, so it "
                "would fail when approved; use a name from `kubectl config get-contexts -o name`"
            )
        if args.option and [o.strip() for o in args.option] != list(COMMAND_OPTIONS):
            raise UsageError(f"a post with --command has the options {' and '.join(COMMAND_OPTIONS)}; drop --option")
        args.option = list(COMMAND_OPTIONS)
    try:
        corrects_id = convert_answer_ref_to_item_id(str(args.corrects)) if args.corrects else None
        check_correction_and_fyi(conn, str(args.kind), corrects_id, bool(args.fyi))
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    is_assistant_answer = config.answers_to_you and args.kind in ANSWER_KINDS and me.handle == config.assistant_handle
    if is_assistant_answer and args.ask is None and corrects_id is None and not args.fyi:
        raise UsageError(ASSISTANT_ANSWER_REFUSAL)
    if args.fyi and args.ask is not None:
        question = conn.execute("SELECT question FROM asks WHERE id = ?", (int(args.ask),)).fetchone()
        if question is not None and question["question"]:
            raise UsageError(
                f"ask #{args.ask} is {config.owner_name}'s question, and --fyi hides its answer from view: drop --fyi"
            )
    if args.fyi and is_assistant_answer and args.ask is None:
        asked = conn.execute(
            "SELECT owner_prompt_at FROM conversations WHERE conversation_id = ?", (me.conversation_id,)
        ).fetchone()
        if asked is not None and asked["owner_prompt_at"] is not None:
            raise UsageError(
                f"this turn answers {config.owner_name}'s own message, and an answer to them is never a status line: drop "
                f"--fyi, and pass --ask N when it answers their question (guild ask add … --question)"
            )
    unclaimed_owner = unclaimed_state = None
    if args.ask is not None and args.kind == "done":
        claimed = conn.execute("SELECT owner, state FROM asks WHERE id = ?", (int(args.ask),)).fetchone()
        if claimed is not None and claimed["state"] in ("open", "in_progress"):
            unclaimed_owner = str(claimed["owner"])
            unclaimed_state = str(claimed["state"])
    if corrects_id is None and _CORRECTION_TITLE_RE.match(str(args.title)):
        print("warning: the title reads as a correction; add --corrects A#N so the dashboard shows it", file=sys.stderr)
    body = sys.stdin.read() if args.body == "-" else str(args.body)
    shown = "\n".join([str(args.title), body, args.what or "", args.why or ""])
    in_buttons = [*args.option, *(c for c in args.cost if c), args.pick_why or ""]
    try:
        if structured:
            body = build_decision_body(
                body, args.what, args.why, list(args.option), list(args.cost), args.pick, args.pick_why
            )
        links = [map_arg_to_link(str(link)) for link in args.link]
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    urls = [link.url for link in links]
    for url in urls:
        if card := convert_app_link_to_card_link(url, config):
            raise UsageError(f"{url} opens a login page with no login: link the sandbox's card instead, --link {card}")
    if args.kind == "done":
        attached = [*([f"ask #{args.ask}"] if args.ask is not None else []), *urls]
        rest = "\n".join([body, args.what or "", args.why or ""])
        if problems := find_state_claim_problems(rest, config.pr_short_names, str(args.title), attached):
            raise UsageError(map_problems_to_refusal(problems))
    if problem := find_unlinked_page_mention(conn, shown, urls, bool(args.no_link), in_buttons):
        raise UsageError(problem)
    if estimates := find_day_estimates("\n".join([shown, *in_buttons])):
        print(f"warning: {map_estimates_to_problem(estimates)}", file=sys.stderr)
    unlabeled = (
        find_unlabeled_numbers(find_card_number_lines(body, args.what, list(args.cost)))
        if args.kind in OPEN_KINDS
        else []
    )
    if unlabeled:
        print(f"warning: {map_numbers_to_warning(unlabeled)}", file=sys.stderr)
    flags = [
        *(["urgent"] if args.urgent else []),
        *(["pin its link"] if args.pin else []),
        *([f"corrects {convert_item_id_to_answer_ref(corrects_id)}"] if corrects_id is not None else []),
        *(["fyi"] if args.fyi else []),
    ]
    if unclaimed_owner:
        print(
            f"warning: ask #{args.ask} is {unclaimed_state}: {unclaimed_owner} has not claimed it done, so it is not "
            "verified yet",
            file=sys.stderr,
        )
    if to := find_post_route(conn, config, me, str(args.kind), args.ask, bool(args.pin)):
        fields = [
            *(f"Answer {n}: {option}" for n, option in enumerate(args.option, 1)),
            *([f"{COMMAND_FIELD}{convert_command_to_waiver_text(args.command)}"] if args.command else []),
            *(f"Link: {link.label}={link.url}" if link.label else f"Link: {link.url}" for link in links),
            *([f"Answers ask #{args.ask}"] if args.ask is not None else []),
            *([f"{NUMBERS_WITHOUT_ORIGIN}: {', '.join(unlabeled)}"] if unlabeled else []),
        ]
        return send_draft(conn, config, me, to, str(args.kind), str(args.title), body, fields, flags)
    try:
        at = now_ms()
        pinned = None
        with transaction(conn):
            item_id = add_post(
                conn, me, str(args.kind), str(args.title), body, links, list(args.option), at, bool(args.urgent),
                args.ask, str(args.command), corrects_id, bool(args.fyi),
            )  # fmt: skip
            if args.ask is not None and args.kind in ANSWER_KINDS:
                mark_ask_told(conn, int(args.ask), at)
            if args.pin:
                source = f"ask #{args.ask}" if args.ask is not None else convert_item_id_to_answer_ref(item_id)
                pinned = pin_link_once(conn, str(args.title), links[0].url, source, me.handle, at)
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    waits = " until the user answers; the answer comes back to this session" if args.kind in OPEN_KINDS else ""
    marks = "".join(f", {flag}" for flag in flags if flag != "pin its link")
    pin = (f"; pinned as #{pinned.id}" if pinned else "; its link was already pinned") if args.pin else ""
    print(f"post #{item_id} ({args.kind}{marks}) is in the user's feed{waits}{pin}")
    if unclaimed_owner and unclaimed_owner != me.handle:
        told = send_from_bridge(
            conn, config, unclaimed_owner,
            f"{me.handle} posted the result of ask #{args.ask} to the user, but you have not claimed it done, so it "
            f"is not verified. Run `guild ask done {args.ask} --claim '<what was done, with evidence>'`.",
            at,
        )  # fmt: skip
        print(f"told {unclaimed_owner} to claim it" if told else f"could not tell {unclaimed_owner} to claim it")
    return 0


# The dashboard puts the assistant's answers on top only by the owner's ask, so one posted without it is lost below.
ASSISTANT_ANSWER_REFUSAL = (
    "pass --ask N of the owner's question (record it first: guild ask add <your handle> --question --summary '…'), "
    "--corrects A#N for a correction, or --fyi for a status line"
)

NUMBERS_WITHOUT_ORIGIN = "numbers without origin"


def map_numbers_to_warning(numbers: list[str]) -> str:
    return (
        f"{NUMBERS_WITHOUT_ORIGIN}: {', '.join(numbers[:5])}; put one word next to each in the What and cost lines: "
        "measured, derived or guess"
    )


def find_post_route(
    conn: sqlite3.Connection, config: Config, me: Party, kind: str, ask: int | None, pin: bool
) -> str | None:
    """The handle a post goes to in place of the owner's feed, or None for the feed. Only the assistant puts questions
    in front of the owner, and results only when it chose them: a worker's post goes to its lead, a lead's question
    and a lead's result that answers no ask and pins nothing go to the assistant. A session under no lead posts as
    before."""
    if me.handle == config.assistant_handle or me.conversation_id == SYSTEM_CONVERSATION:
        return None
    if me.conversation_id in find_lead_conversations(conn):
        if kind in ANSWER_KINDS and (ask is not None or pin):
            return None
        return config.assistant_handle
    row: sqlite3.Row | None = conn.execute(
        "SELECT surface FROM instances WHERE conversation_id = ? AND ended_at IS NULL ORDER BY first_seen_at DESC",
        (me.conversation_id,),
    ).fetchone()
    lead_surface = find_lead_of(conn, str(row["surface"]) if row else None)[1]
    if lead_surface is None:
        return None
    lead: sqlite3.Row | None = conn.execute("SELECT handle FROM surfaces WHERE surface = ?", (lead_surface,)).fetchone()
    return str(lead["handle"]) if lead and lead["handle"] else config.assistant_handle


def split_at_spaces(text: str, room: int) -> list[str]:
    """Parts of at most `room` chars, each ending at a space or line break where one exists, so a link or a page
    citation is never cut in two (each part is checked on its own)."""
    parts: list[str] = []
    while len(text) > room:
        cut = max(text.rfind(" ", 0, room), text.rfind("\n", 0, room))
        cut = cut if cut > 0 else room
        parts.append(text[:cut])
        text = text[cut:].lstrip(" ")
    return [*parts, text] if text else parts


def split_draft(text: str) -> list[str]:
    """The draft as messages within the length limit, numbered when more than one, each cut at a space."""
    if len(text) <= BODY_MAX_CHARS:
        return [text]
    count = 2
    # The prefix grows with the part count, and splitting at spaces can need more parts than length alone says.
    while len(parts := split_at_spaces(text, BODY_MAX_CHARS - len(f"(part {count} of {count}) "))) > count:
        count = len(parts)
    return [f"(part {n} of {len(parts)}) {part}" for n, part in enumerate(parts, 1)]


def send_draft(
    conn: sqlite3.Connection,
    config: Config,
    me: Party,
    to: str,
    kind: str,
    title: str,
    body: str,
    fields: list[str],
    flags: list[str],
) -> int:
    """A post the owner should not see straight away, as a draft message to `to` with every field, delivered like any
    message so an idle recipient wakes; one too long for a message goes out in parts, never cut."""
    head = f"Draft {kind} post{' (' + ', '.join(flags) + ')' if flags else ''}, not shown to the owner: {title}"
    text = "\n".join(part for part in (head, body.strip(), "\n".join(fields)) if part)
    parts = split_draft(text)
    mark = TO_ASSISTANT if to == config.assistant_handle else WORKER_REPORT
    sent: list[int] = []
    try:
        with transaction(conn):
            reject_locked_sender(conn, config, me)
            recipients = [resolve_handle(conn, to)]
            reject_locked_recipients(conn, config, recipients)
            for part in parts:
                result = send_message(conn, me, recipients, "info", part, now_ms())
                conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (mark, result.message_id))
                sent.append(result.message_id)
    except (MessageStateError, AddressError) as exc:
        raise UsageError(str(exc)) from exc
    nudge_recipients(recipients)
    for message_id in sent:
        spawn_typed_delivery(message_id, recipients)
    print(
        f"sent to {to} as draft message #{', #'.join(map(str, sent))}, not the owner's feed: a worker's post goes to "
        "its lead; a lead's question, and a lead's result without --ask N or --pin, go to the assistant, who posts "
        "what the owner should see"
    )
    return 0


def _withdraw_post(conn: sqlite3.Connection, me: Party, text: str, assistant: str) -> int:
    if not text.isdecimal():
        raise UsageError("bridge post resolve N: N is the post's number")
    try:
        with transaction(conn):
            withdraw_post(conn, me, int(text), now_ms(), assistant)
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    print(f"post #{text} withdrawn")
    return 0


def cmd_tell_user(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    reject_outside_guild(conn, config)
    me = current_party(conn)
    if problem := find_unlinked_page_mention(conn, str(args.text), [], bool(args.no_link)):
        raise UsageError(f'{problem}. tell-user carries no link: use `bridge post {args.kind} "…" --link …`')
    if estimates := find_day_estimates(str(args.text)):
        print(f"warning: {map_estimates_to_problem(estimates)}", file=sys.stderr)
    if config.answers_to_you and args.kind in ANSWER_KINDS and me.handle == config.assistant_handle:
        raise UsageError(f"use bridge post {args.kind}: {ASSISTANT_ANSWER_REFUSAL}")
    if to := find_post_route(conn, config, me, str(args.kind), None, False):
        return send_draft(conn, config, me, to, str(args.kind), str(args.text), "", [], [])
    try:
        with transaction(conn):
            item_id = add_post(conn, me, str(args.kind), str(args.text), "", [], [], now_ms())
    except MessageStateError as exc:
        raise UsageError(str(exc)) from exc
    print(f"post #{item_id} ({args.kind}) is in the user's feed")
    return 0


def cmd_board(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    reject_outside_guild(conn, config)
    me = current_party(conn)
    prod_alarm = read_now_reason(args, config, me)
    at = now_ms()
    if args.text:
        try:
            with transaction(conn):
                reject_locked_sender(conn, config, me)
                result = post_to_board(
                    conn,
                    me,
                    str(args.text),
                    args.topic,
                    at,
                    config,
                    args.type,
                    args.thread,
                    args.link,
                    bool(args.now),
                    prod_alarm,
                )
                wake = [] if result.paused else find_leads_to_wake(conn, config, str(args.text), me)
        except MessageStateError as exc:
            raise UsageError(str(exc)) from exc
        nudge_recipients(result.recipients)
        spawn_when_ripe(conn, config, result.message_id, wake)
        if result.paused:
            print(
                f"board #{result.message_id}; thread paused after {MAX_AGENT_HOPS} agent hops: "
                "delivered to nobody until the user posts in it"
            )
            return 0
        reached = ", ".join(r.handle for r in result.recipients) or "nobody directly (mention @handle or a PR/issue)"
        print(f"board #{result.message_id}; delivered to: {reached}. The user and every session can read it.")
        return 0
    with transaction(conn):
        rows = list_board(conn)
        mark_seen_in_inbox(conn, me.conversation_id, [int(r["id"]) for r in rows], at)
    if not rows:
        print("board empty")
        return 0
    for row in reversed(rows):
        when = map_ms_to_local_time(int(row["created_at"]))
        topic = f" [{row['topic']}]" if row["topic"] else ""
        replies = f" ({row['replies']} replies: bridge show {row['id']})" if row["replies"] else ""
        print(f"#{row['id']} {when} {row['from_handle']}{topic}{replies}\n{row['body']}\n")
    print('Answer a post: bridge reply N "…"')
    return 0


def print_wake_lines(
    conn: sqlite3.Connection,
    config: Config,
    sender: Party,
    message_id: int,
    recipients: list[Recipient],
) -> None:
    # A locked tab is out of the team: its message waits for the next hook, and it is told of no way to wake anyone.
    if is_conversation_locked(conn, config, sender.conversation_id):
        return
    leads, workers, siblings, assistants, asked, held = wake_typed_recipients(
        conn, config, sender, message_id, recipients
    )
    roles = ((leads, "a team lead"), (workers, "your worker"), (siblings, "a fellow worker"))
    for recipients_of, role in (*roles, (assistants, "the assistant"), (asked, "asked to answer")):
        for recipient in recipients_of:
            if recipient in held:
                print(
                    f"{recipient.handle} gets this with its next batch "
                    f"({config.batch_count} waiting or {config.batch_age_min:g} min)."
                )
            else:
                print(f"{recipient.handle} is {role}: this is typed into its tab as soon as it is idle.")
    # A delivery mark admits every recipient of the message, so only an unmarked one is certain to wake nobody.
    if not (leads or workers or siblings or assistants or asked):
        print_unwoken_lines(conn, config, sender, recipients)


def print_unwoken_lines(conn: sqlite3.Connection, config: Config, sender: Party, recipients: list[Recipient]) -> None:
    lead_conversations = find_lead_conversations(conn)
    for recipient in recipients:
        if (
            recipient.pid
            and recipient.conversation_id not in (sender.conversation_id, *lead_conversations)
            and not is_conversation_locked(conn, config, recipient.conversation_id)
        ):
            print(f"{recipient.handle} reads this at its next turn; bridge does not wake it for your messages.")


def wake_typed_recipients(
    conn: sqlite3.Connection, config: Config, sender: Party, message_id: int, recipients: list[Recipient]
) -> tuple[list[Recipient], list[Recipient], list[Recipient], list[Recipient], list[Recipient], list[Recipient]]:
    """Runs after the commit: what is not typed still waits for the recipient's next hook. Before the last come those
    typed only because the message is a request; last, the typed recipients whose batch holds it."""
    workers = find_worker_recipients(conn, config, sender, recipients)
    assistants = [r for r in find_assistant_recipients(conn, config, sender, recipients) if r not in workers]
    leads = [
        r for r in find_lead_recipients(conn, config, sender, recipients) if r not in workers and r not in assistants
    ]
    siblings = [
        r for r in find_sibling_recipients(conn, config, sender, recipients) if r not in leads and r not in assistants
    ]
    marked = [*leads, *workers, *siblings, *assistants]
    if marked:
        # deliver_typed admits a lead by any mark and the others only by their own, and it admits both of those.
        post_type = (
            LEAD_TO_WORKER if workers else WORKER_TO_WORKER if siblings else TO_ASSISTANT if assistants else TO_LEAD
        )
        with transaction(conn):
            conn.execute("UPDATE messages SET post_type = ? WHERE id = ?", (post_type, message_id))
    asked = [r for r in find_request_recipients(conn, config, sender, message_id, recipients) if r not in marked]
    held = spawn_when_ripe(conn, config, message_id, [*marked, *asked])
    return leads, workers, siblings, assistants, asked, held


def find_request_recipients(
    conn: sqlite3.Connection, config: Config, sender: Party, message_id: int, recipients: list[Recipient]
) -> list[Recipient]:
    """The live tabs a direct request wakes, whoever sent it."""
    if conn.execute("SELECT kind FROM messages WHERE id = ?", (message_id,)).fetchone()["kind"] != "request":
        return []
    return [
        r
        for r in recipients
        if r.pid
        and r.conversation_id != sender.conversation_id
        and not is_conversation_locked(conn, config, r.conversation_id)
    ]


def spawn_when_ripe(
    conn: sqlite3.Connection, config: Config, message_id: int, recipients: list[Recipient]
) -> list[Recipient]:
    """Starts a typer for each recipient whose batch is ripe; it types the tab's oldest waiting message first. Returns
    the others, whose batch holds it."""
    held: list[Recipient] = []
    for recipient in recipients:
        if not is_batch_ripe(conn, config, recipient.conversation_id, now_ms()):
            held.append(recipient)
            continue
        spawn_typed_delivery(message_id, [recipient])
    return held


def find_worker_recipients(
    conn: sqlite3.Connection, config: Config, sender: Party, recipients: list[Recipient]
) -> list[Recipient]:
    session = find_conversation_tab(conn, sender.conversation_id)
    if not session or not is_lead_tab(conn, session):
        return []
    return find_own_workers(conn, recipients, session, read_tree(config))


def find_sibling_recipients(
    conn: sqlite3.Connection, config: Config, sender: Party, recipients: list[Recipient]
) -> list[Recipient]:
    """The other workers under a worker sender's parent tab, with wake_fellow_workers on. A lead's tab has its own
    rule."""
    if not config.wake_fellow_workers:
        return []
    session = find_conversation_tab(conn, sender.conversation_id)
    if not session or is_lead_tab(conn, session):
        return []
    tree = read_tree(config)
    parent = find_tab_parent(conn, tree, session)
    if not parent:
        return []
    others = [r for r in recipients if r.conversation_id != sender.conversation_id]
    return find_own_workers(conn, others, parent, tree)


def nudge_recipients(recipients: list[Recipient]) -> None:
    """The message is already committed; a failed hint only delays mid-turn delivery by the recheck interval."""
    for recipient in recipients:
        if not recipient.pid:
            continue
        try:
            write_hint(recipient.pid, HINT_SENT)
        except OSError as exc:
            print(f"warning: could not flag {recipient.handle} for mid-turn delivery: {exc}", file=sys.stderr)


def map_message_to_text(row: sqlite3.Row, show_recipients: bool = False) -> str:
    when = map_ms_to_local_time(int(row["created_at"]), "%H:%M")
    kind = str(row["kind"]).upper() if row["kind"] == "request" else str(row["kind"])
    target = f" → {row['recipients']}" if show_recipients and row["recipients"] else ""
    keys = row.keys()
    state = ""
    if "done_at" in keys:
        if row["done_at"]:
            state = " [done]"
        elif row["declined_at"]:
            state = " [declined]"
        elif row["acked_at"] and row["kind"] == "request":
            state = " [acked]"
    if row["cancelled_at"]:
        state = " [cancelled]"
    return f"#{row['id']} {kind} {when} from {row['from_handle']}{target}{state}\n{row['body']}"


def convert_duration_to_seconds(text: str) -> int:
    units = {"s": 1, "m": 60, "h": 3600}
    try:
        return int(text[:-1]) * units[text[-1]] if text[-1] in units else int(text) * 60
    except (ValueError, IndexError) as exc:
        raise argparse.ArgumentTypeError(f"bad duration {text!r}; use 15m, 2h or 90s") from exc
