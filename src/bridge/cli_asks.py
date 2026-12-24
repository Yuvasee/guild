import argparse
import json
import re
import sqlite3
import sys
from dataclasses import asdict
from datetime import datetime

from bridge.asks import (
    SUMMARY_HINT,
    WAIT_ON,
    Actor,
    Ask,
    AskError,
    add_ask,
    assign_verifiers,
    change_ask_refs,
    claim_ask_done,
    close_ask,
    convert_wait_to_text,
    drop_ask,
    find_named_prs,
    find_open_duplicate,
    get_ask,
    link_card_to_ask,
    list_ask_events,
    list_asks,
    list_unassigned_claims,
    map_owner_name_to_wait_on,
    map_wait_on_arg_to_stored,
    note_ask,
    post_verified_batch,
    reopen_ask,
    set_ask_summary,
    start_ask,
    tell_assistant_of_drop,
    tell_owner_of_verifier_reopen,
    verify_ask,
    wait_ask,
)
from bridge.board import Party, resolve_handle
from bridge.claim_check import find_reproduced_without_log, find_state_claim_problems, map_problems_to_refusal
from bridge.cli_board import nudge_recipients
from bridge.config import Config
from bridge.db import map_ms_to_local_time, now_ms, transaction
from bridge.errors import UsageError
from bridge.feed import spawn_typed_delivery
from bridge.identity import current_party, ensure_current_instance
from bridge.leads import LeadError, find_lead_on_surface, get_lead, is_assistant_surface, is_surface_locked
from bridge.review_worktree import REVIEW_LARGE_LOC

WORDS_SHOWN_CHARS = 100


def add_ask_commands(sub: "argparse._SubParsersAction[argparse.ArgumentParser]", owner_name: str) -> None:  # pyright: ignore[reportPrivateUsage]
    ask = sub.add_parser("ask", help="the owner's asks, each taken to verified with evidence of what they would see")
    ask_sub = ask.add_subparsers(dest="ask_command", required=True)
    p = ask_sub.add_parser("add", help="record an ask in the owner's own words")
    p.add_argument("owner", help="the lead that answers for it, or the assistant's handle")
    p.add_argument("--words", help="the owner's words verbatim; default: stdin")
    p.add_argument(
        "--summary",
        help="one plain sentence of what the ask is about, shown in the owner's asks list (required for a lead or the "
        "assistant)",
    )
    p.add_argument("--from", dest="from_id", type=int, metavar="N", help="quote message N's body as the words")
    p.add_argument(
        "--ref",
        action="append",
        default=[],
        help="a PR, issue or page URL; a PR this ask changes: its URL with #rework; repeat",
    )
    p.add_argument("--question", action="store_true", help="the owner asked it as a question; kept in the ledger")
    p.add_argument(
        "--again", action="store_true", help="a real second ask, though an open one has the same words or ref"
    )
    p.set_defaults(func=cmd_ask_add)
    p = ask_sub.add_parser("list", help="asks not closed, oldest first")
    p.add_argument("--owner")
    p.add_argument("--all", action="store_true", help="closed ones too")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_ask_list)
    p = ask_sub.add_parser("show", help="one ask with its history")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_ask_show)
    p = ask_sub.add_parser("start", help="open → in_progress; on one in progress, ends its wait")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_ask_start)
    p = ask_sub.add_parser(
        "note",
        help="news on an ask not done yet or not verified yet; it counts as an update. --ref and --drop-ref alone "
        "change its refs and nothing else",
    )
    p.add_argument("id", type=int)
    p.add_argument("text", nargs="?")
    p.add_argument(
        "--ref",
        action="append",
        default=[],
        help="a PR, issue or page URL to add; a PR this ask changes: its URL with #rework; repeat",
    )
    p.add_argument("--drop-ref", action="append", default=[], metavar="URL", help="a ref to remove; repeat")
    p.add_argument("--summary", help="set or fix its one-sentence summary; not an update")
    p.set_defaults(func=cmd_ask_note)
    p = ask_sub.add_parser(
        "wait",
        help="it cannot move: its reminders pause until its next start, done, verify or reopen (a note keeps it "
        "unless claimed), or until --until passes",
    )
    p.add_argument("id", type=int)
    owner_word = map_owner_name_to_wait_on(owner_name)
    ons = (owner_word, *WAIT_ON) if owner_word else WAIT_ON
    shown = "|".join(on for on in ons if on != "owner" or not owner_word)
    when = p.add_mutually_exclusive_group(required=True)
    when.add_argument(
        "--on",
        choices=ons,
        metavar=shown,
        help=f"who or what it waits on; --on {owner_word or 'owner'}: waiting on {owner_name}",
    )
    p.add_argument("--card", metavar="Q#M", help="the open question card on the owner's feed that stands for it")
    when.add_argument(
        "--until",
        metavar="YYYY-MM-DD[THH:MM]",
        help="its owner pauses it until then, local time (a date alone: its 00:00); reminders resume after",
    )
    p.add_argument("why", help="who exactly, and for what")
    p.set_defaults(func=cmd_ask_wait)
    p = ask_sub.add_parser(
        "done",
        help="claim it done; bridge picks a live lead to verify it and sends it the ask: the configured verifier lead, "
        "else the one with the fewest open verifications, never the ask's owner, the claimer or the claimer's lead; "
        "none fits: the assistant verifies it after a day",
    )
    p.add_argument("id", type=int)
    p.add_argument("--claim", required=True, help="what was done and where it lives")
    p.set_defaults(func=cmd_ask_done)
    p = ask_sub.add_parser(
        "assign-verifiers",
        help="pick a verifier for every claim that has none, by the same rule, and send each verifier one message "
        "listing its asks (a lead or the assistant)",
    )
    p.set_defaults(func=cmd_ask_assign_verifiers)
    p = ask_sub.add_parser(
        "verify",
        help="done_claimed → closed, with evidence of what the owner would see: verified closes it at once, by the "
        "owner's standing rule; a reopen brings it back",
    )
    p.add_argument("id", type=int)
    p.add_argument("--evidence", required=True, help="what the owner would see, and where")
    p.add_argument("--how", required=True, help="a URL, a screenshot path, or a command and its output")
    p.set_defaults(func=cmd_ask_verify)
    p = ask_sub.add_parser(
        "summary",
        help="one message to the assistant listing the asks you verified that were not told yet; one per batch",
    )
    p.set_defaults(func=cmd_ask_summary)
    p = ask_sub.add_parser(
        "close", help="verified → closed, for an ask verified before verification closed it (the assistant only)"
    )
    p.add_argument("id", type=int)
    p.add_argument("--dropped", metavar="WHY", help="close an unfinished ask the owner let go, and why")
    p.set_defaults(func=cmd_ask_close)
    p = ask_sub.add_parser(
        "drop", help="close an ask not yet claimed as obsolete, with why (its owner session or the assistant)"
    )
    p.add_argument("id", type=int)
    p.add_argument("why", help="why it is no longer wanted; kept in its history")
    p.set_defaults(func=cmd_ask_drop)
    p = ask_sub.add_parser("reopen", help="back to open: the result is not what the owner asked for")
    p.add_argument("id", type=int)
    p.add_argument("--why", required=True)
    p.set_defaults(func=cmd_ask_reopen)


# "doc registered", "review doc … re-registered", "registered the doc"
_DOC_REGISTERED_RE = re.compile(r"\bdoc\b[^.;\n]{0,60}?\bregistered\b|\bregistered\b[^.;\n]{0,30}?\bdoc\b", re.I)


def find_claimed_docs_missing(conn: sqlite3.Connection, config: Config, ask_id: int, claim: str) -> list[str]:
    """The open large PRs the claim or the ask's refs name that have no registered doc, when the claim says one is."""
    if not _DOC_REGISTERED_RE.search(claim):
        return []
    rows = {
        str(r["ref"]).lower(): r
        for r in conn.execute("SELECT ref, loc, doc_file FROM review_prs WHERE closed_at IS NULL")
    }
    text = " ".join([claim, *get_ask(conn, ask_id).refs])
    return [
        str(rows[ref]["ref"]).removeprefix("pr:")
        for ref in sorted(find_named_prs(text, list(rows), config.review_org))
        if ref in rows and int(rows[ref]["loc"]) >= REVIEW_LARGE_LOC and rows[ref]["doc_file"] is None
    ]


def cmd_ask_add(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    me = current_actor(conn, config)
    if args.summary is None and me.role != "other":
        raise AskError(f"give --summary '…': {SUMMARY_HINT}")
    owner = resolve_ask_owner(conn, config, str(args.owner))
    if args.from_id is not None:
        if args.words is not None:
            raise AskError("--from quotes a message; give --words or --from, not both")
        row = conn.execute("SELECT body FROM messages WHERE id = ?", (args.from_id,)).fetchone()
        if row is None:
            raise AskError(f"no message #{args.from_id}")
        words, source = str(row["body"]), f"#{args.from_id}"
    elif args.words is not None:
        words, source = str(args.words), "tab"
    else:
        if sys.stdin.isatty():
            raise AskError("give the owner's words: --words '…', --from N, or stdin")
        words, source = sys.stdin.read(), "tab"
    for ref in args.ref:
        if not str(ref).startswith(("https://", "http://")):
            raise AskError(f"a ref is a URL: {ref!r}")
    refs = [str(r) for r in args.ref]
    with transaction(conn):
        if not args.again and (same := find_open_duplicate(conn, words, refs)) is not None:
            raise AskError(
                f"ask #{same.id} (owner {same.owner}, {same.state}) is open with the same words or ref: add news "
                f"with `guild ask note {same.id}`; `--again` only for a real second ask"
            )
        ask = add_ask(conn, owner, me.handle, words, source, refs, now_ms(), bool(args.question), args.summary)
    print(f"#{ask.id} open, owner {ask.owner}")
    for url in list_queued_pr_urls(conn, config, " ".join(filter(None, [words, args.summary, *refs]))):
        if not any(ref.startswith(f"{url}#") for ref in refs):
            print(
                f"only if this ask changes the PR: guild ask note {ask.id} --ref {url}#rework, so it leaves Open "
                "while you work on it"
            )
    return 0


def list_queued_pr_urls(conn: sqlite3.Connection, config: Config, text: str) -> list[str]:
    """The URLs of PRs open in the owner's review queue that the text names."""
    urls = {
        str(r["ref"]).lower(): str(r["url"])
        for r in conn.execute("SELECT ref, url FROM review_prs WHERE closed_at IS NULL")
    }
    return [urls[ref] for ref in sorted(find_named_prs(text, list(urls), config.review_org)) if ref in urls]


def cmd_ask_list(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    owner = str(args.owner).strip().lstrip("@").lower() if args.owner else None
    asks = list_asks(conn, owner, include_closed=bool(args.all))
    if args.json:
        print(json.dumps([asdict(a) for a in asks], indent=2, ensure_ascii=False))
        return 0
    if not asks:
        print("no asks" if args.all else "no open asks")
    now = now_ms()
    for ask in asks:
        words = ask.summary or "(no summary: `guild ask note N --summary '…'`) " + " ".join(ask.words.split())
        words = words if len(words) <= WORDS_SHOWN_CHARS else words[: WORDS_SHOWN_CHARS - 1] + "…"
        idle = convert_ms_to_age(now - ask.updated_at)
        on = convert_wait_to_text(ask, config.owner_name, now)
        wait = f", {on}" if on else ""
        print(f"#{ask.id:<4} {ask.owner:<10} {ask.state:<12} {convert_ms_to_age(now - ask.created_at):>4} old, "
              f"{idle} since update{wait}  {words}")  # fmt: skip
    return 0


def cmd_ask_show(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    ask = get_ask(conn, int(args.id))
    print(convert_ask_to_text(ask, now_ms(), config.owner_name))
    for event in list_ask_events(conn, ask.id):
        stamp = _stamp(int(event["at"]))
        what = event["state"] or "note"
        note = f": {event['note']}" if event["note"] else ""
        print(f"  {stamp} {event['by']} {what}{note}".replace("\n", "\n    "))
    return 0


def cmd_ask_start(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    with transaction(conn):
        ask = start_ask(conn, int(args.id), actor, now_ms())
    print(f"#{ask.id} in progress")
    return 0


def cmd_ask_note(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    added, dropped = [str(r) for r in args.ref], [str(r) for r in args.drop_ref]
    if args.text is None and not added and not dropped and args.summary is None:
        raise AskError("a note says what changed, or --ref / --drop-ref change its refs, or --summary sets its summary")
    with transaction(conn):
        if args.summary is not None:
            set_ask_summary(conn, int(args.id), actor, str(args.summary), now_ms())
        if added or dropped:
            change_ask_refs(conn, int(args.id), actor, added, dropped, now_ms())
        if args.text is not None:
            note_ask(conn, int(args.id), actor, str(args.text), now_ms())
    ask = get_ask(conn, int(args.id))
    if args.summary is not None:
        print(f"#{ask.id} summary: {ask.summary}")
    if added or dropped:
        print(f"#{ask.id} refs: {' '.join(ask.refs) or 'none'}")
    if args.text is not None:
        print(f"#{ask.id} noted ({ask.state})")
    return 0


def cmd_ask_wait(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    now = now_ms()
    on = None if args.on is None else map_wait_on_arg_to_stored(str(args.on), config.owner_name)
    until = None if args.until is None else map_local_time_arg_to_ms(str(args.until))
    card = None if args.card is None else int(str(args.card).upper().removeprefix("Q#"))
    with transaction(conn):
        ask = wait_ask(conn, int(args.id), actor, on, str(args.why), now, until)
        if card is not None:
            link_card_to_ask(conn, ask.id, card)
    after = "it moves" if until is None else "then, or until it moves"
    print(f"#{ask.id} {convert_wait_to_text(ask, config.owner_name, now)}; no reminders until {after}")
    return 0


_NOT_BUILT_RE = re.compile(r"^\s*not built:", re.I | re.M)


def cmd_ask_done(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    if problems := find_state_claim_problems(str(args.claim), config.pr_short_names):
        raise UsageError(map_problems_to_refusal(problems))
    if config.ask_claim_not_built and get_ask(conn, int(args.id)).refs and not _NOT_BUILT_RE.search(str(args.claim)):
        raise UsageError(
            f"#{args.id} points at refs, so the claim needs a line starting 'Not built:' that says which items "
            "of the plan or refs were not built, or 'Not built: none'"
        )
    if missing_docs := find_claimed_docs_missing(conn, config, int(args.id), str(args.claim)):
        raise UsageError(
            f"the claim says a review doc is registered, but {', '.join(missing_docs)} has none: register it with "
            "`guild review doc` and check its page answers 200 first"
        )
    if find_reproduced_without_log(str(args.claim)):
        print(
            "warning: the claim says REPRODUCED but cites no log path or URL; save the command's raw output "
            "outside your worktree and cite it",
            file=sys.stderr,
        )
    with transaction(conn):
        ask = claim_ask_done(conn, int(args.id), actor, str(args.claim), now_ms())
        picked, sent = assign_verifiers(conn, config, [ask], now_ms())
    for message_id, recipient in sent:
        spawn_typed_delivery(message_id, [recipient])
    lead = picked[0][1] if picked else None
    who = (
        f"{lead.name} verifies it and is told"
        if lead
        else f"no live lead fits, so {config.assistant_handle} verifies it after a day"
    )
    print(f"#{ask.id} done_claimed by {actor.handle}; {who}")
    return 0


def cmd_ask_assign_verifiers(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    if actor.role == "other":
        raise AskError("only a lead or the assistant assigns verifiers")
    with transaction(conn):
        picked, sent = assign_verifiers(conn, config, list_unassigned_claims(conn), now_ms())
    for message_id, recipient in sent:
        spawn_typed_delivery(message_id, [recipient])
    if not picked:
        print("no claim without a verifier")
    for ask, lead in picked:
        print(f"#{ask.id} → {lead.name if lead else f'none fits or could be told: {config.assistant_handle} has it'}")
    return 0


def cmd_ask_verify(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    at = now_ms()
    with transaction(conn):
        ask = verify_ask(
            conn,
            int(args.id),
            actor,
            str(args.evidence),
            str(args.how),
            at,
            config.ask_autoclose_decision,
            config.autonomy_for("verify") == "owner",
        )
    told = (
        f"; {config.owner_name} already has its result in Answers"
        if ask.told_at is not None
        else f"; it goes into your next `guild ask summary` to {config.assistant_handle}, who tells the owner"
    )
    print(f"#{ask.id} verified by {actor.handle} and closed{told}")
    return 0


def cmd_ask_summary(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    with transaction(conn):
        message_id, listed, left = post_verified_batch(
            conn, config, Party(actor.conversation_id, actor.handle), now_ms()
        )
    assistant = [resolve_handle(conn, config.assistant_handle)]
    nudge_recipients(assistant)
    spawn_typed_delivery(message_id, assistant)
    more = f"; {left} more wait for the next summary" if left else ""
    print(
        f"message #{message_id} to {config.assistant_handle} lists {listed} verified ask{'' if listed == 1 else 's'}"
        f" (it picks what reaches the owner){more}"
    )
    return 0


def cmd_ask_close(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    if actor.role != "assistant":
        raise AskError(
            f"only {config.assistant_handle} closes an ask, relaying the owner; the page has the owner's own button"
        )
    with transaction(conn):
        ask = close_ask(
            conn,
            int(args.id),
            "assistant",
            actor.handle,
            now_ms(),
            args.dropped,
            accept_claim=config.autonomy_for("verify") == "owner",
        )
    print(f"#{ask.id} closed")
    return 0


def cmd_ask_drop(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    with transaction(conn):
        ask = drop_ask(conn, int(args.id), actor, str(args.why), now_ms())
        told = [] if actor.role == "assistant" else tell_assistant_of_drop(conn, config, ask, str(args.why), now_ms())
    nudge_recipients([recipient for _, recipient in told])
    print(f"#{ask.id} closed as dropped" + (f"; {config.assistant_handle} is told at its next turn" if told else ""))
    return 0


def cmd_ask_reopen(args: argparse.Namespace, conn: sqlite3.Connection, config: Config) -> int:
    actor = current_actor(conn, config)
    with transaction(conn):
        ask = reopen_ask(conn, int(args.id), actor.handle, str(args.why), now_ms())
        told = tell_owner_of_verifier_reopen(conn, config, ask, actor.handle, now_ms())
    for message_id, recipient in told:
        spawn_typed_delivery(message_id, [recipient])
    print(f"#{ask.id} open again" + (f"; {ask.owner} is told" if told else ""))
    return 0


def resolve_ask_owner(conn: sqlite3.Connection, config: Config, name: str) -> str:
    wanted = name.strip().lstrip("@").lower()
    if wanted == config.assistant_handle.lower():
        return config.assistant_handle
    try:
        lead = get_lead(conn, wanted)
    except LeadError as exc:
        raise AskError(f"an ask's owner is a lead or {config.assistant_handle}; {name!r} is neither") from exc
    if lead.retired_at is not None:
        raise AskError(f"{lead.display_name} is retired")
    return lead.name


def current_actor(conn: sqlite3.Connection, config: Config) -> Actor:
    me = current_party(conn)
    row = conn.execute(
        "SELECT surface FROM instances WHERE instance_id = ?", (ensure_current_instance(conn),)
    ).fetchone()
    surface = row["surface"] if row else None
    if is_surface_locked(conn, config, surface):
        raise AskError("this tab is locked, and Guild ignores locked tabs")
    if is_assistant_surface(conn, config, surface):
        role = "assistant"
    elif find_lead_on_surface(conn, surface) is not None:
        role = "lead"
    else:
        role = "other"
    return Actor(handle=me.handle, conversation_id=me.conversation_id, role=role)


def convert_ask_to_text(ask: Ask, now: int, owner_name: str) -> str:
    lines = [
        f"#{ask.id} {ask.state}, owner {ask.owner}, recorded by {ask.recorded_by} from {ask.source}, "
        f"{convert_ms_to_age(now - ask.created_at)} old",
        "  summary: " + (ask.summary or "none yet"),
        "  words: " + ask.words.replace("\n", "\n    "),
    ]
    if ask.refs:
        lines.append("  refs: " + " ".join(ask.refs))
    if ask.claim:
        lines.append(f"  claim ({ask.claim_by}): {ask.claim}")
    if ask.verifier:
        lines.append(f"  verifier: {ask.verifier}")
    if ask.evidence:
        lines.append(f"  evidence ({ask.evidence_by}): {ask.evidence}\n  how: {ask.evidence_how}")
    on = convert_wait_to_text(ask, owner_name, now)
    if on and ask.wait_at is not None:
        lines.append(f"  {on} ({ask.wait_by}, {convert_ms_to_age(now - ask.wait_at)} ago): {ask.wait_why}")
    if ask.reopen_why:
        lines.append(f"  reopened: {ask.reopen_why}")
    if ask.state == "closed":
        lines.append(f"  closed: {ask.closed_how or 'dropped by its owner session'}")
    return "\n".join(lines)


def convert_ms_to_age(ms: int) -> str:
    minutes = max(0, ms) // 60_000
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 48 * 60:
        return f"{minutes // 60}h"
    return f"{minutes // 1440}d"


def _stamp(at_ms: int) -> str:
    return map_ms_to_local_time(at_ms)


def map_local_time_arg_to_ms(value: str) -> int:
    for shape in ("%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(value, shape).timestamp() * 1000)
        except ValueError:
            continue
    raise AskError(f"--until {value!r}: YYYY-MM-DD or YYYY-MM-DDTHH:MM, local time")
