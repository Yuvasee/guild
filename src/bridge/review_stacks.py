import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass, replace

from bridge.backport import is_backport_base
from bridge.review_deps import map_dependencies_to_quotes, map_sentence_to_quote, map_states_to_blockers
from bridge.review_github import OpenPr


@dataclass(frozen=True)
class Dependencies:
    blockers: tuple[str, ...] = ()
    """Why it waits whatever its siblings do: its body holds the merge in words, it is stacked on an open PR, one it
    merges after outside them is not merged, or its merge-after order runs in a cycle."""
    sibling_waits: tuple[str, ...] = ()
    """Siblings it merges after: one its body says it merges after, or a backport's main PR."""
    siblings: tuple[str, ...] = ()
    """Open queue PRs it merges together with: one body says the two go together, directly or through a chain."""
    sibling_quotes: tuple[tuple[str, str], ...] = ()
    """(sibling ref, quote of the sentence that put it in the group) for each sibling a sentence made."""


def map_prs_to_dependencies(
    prs: list[OpenPr],
    states: dict[str, str | None],
    backport_bases: tuple[str, ...] = (),
    waived: Collection[str] = (),
) -> dict[str, Dependencies]:
    """Each open PR's waits on the PRs it names. Two that a body says go together, or that each say they merge after
    the other, are siblings: each merges once all are ready, in the order their depends_on gives. Those stacked on a
    PR are left out of its waits: a stack's bottom PR whose body lists the whole stack would otherwise wait for its
    own children. A backport in `waived` (its ref: the owner let it merge without review) waits for no PR it only
    names, except those in its `copies`, and is no sibling of a PR that is not a backport; what its body says it merges
    after still holds."""
    free = {pr.ref for pr in prs if pr.ref in waived and is_backport_base(backport_bases, pr.base)}
    prs = [
        replace(pr, must_merge=(*(r for r, _ in pr.dependencies), *pr.copies)) if pr.ref in free else pr for pr in prs
    ]
    children: dict[str, list[str]] = {}
    for pr in prs:
        if pr.stack_parent:
            children.setdefault(pr.stack_parent.casefold(), []).append(pr.ref.casefold())
    said_with = {(_map_ref_to_key(pr.ref), r.casefold()): (pr.ref, s) for pr in prs for r, s in pr.goes_with}
    # Two backports onto different branches name each other: neither is the other's default-branch PR.
    backports = {_map_ref_to_key(pr.ref) for pr in prs if is_backport_base(backport_bases, pr.base)}
    must = {_map_ref_to_key(pr.ref): {r.casefold() for r in pr.must_merge} - backports for pr in prs}
    refs = {_map_ref_to_key(pr.ref): pr.ref for pr in prs}
    stacked = {_map_ref_to_key(pr.ref): list_stacked_on(children, pr.ref.casefold()) for pr in prs}
    # Only open PRs pair, and a PR stacked on another is no pair with it: the stack gives their order.
    said_with = {
        (key, other): said
        for (key, other), said in said_with.items()
        if other in must
        and other not in stacked[key]
        and key not in stacked[other]
        and not any(refs[a] in free and b not in backports for a, b in ((key, other), (other, key)))
    }
    groups = map_pairs_to_sibling_groups(set(said_with), must, stacked)
    # A sibling reached through a chain quotes a sentence that brought it into the group.
    first_said: dict[str, tuple[str, str]] = {}
    for pair in sorted(said_with):
        for end in pair:
            first_said.setdefault(end, said_with[pair])
    found: dict[str, Dependencies] = {}
    for pr in prs:
        key = _map_ref_to_key(pr.ref)
        group = groups.get(key, set()) - {key}
        skipped = stacked[key] | group
        strict = tuple(r for r in pr.must_merge if r.casefold() not in backports)
        said = map_dependencies_to_quotes(pr.dependencies)
        # A cycle keeps the whole group from merging: it is a wait of its own, not an order among siblings.
        cycle = tuple(
            f"waits for {refs[other].removeprefix('pr:')} to merge, which merges after this one: a cycle no merge can "
            f"start{map_sentence_to_quote(said.get(other))}"
            for other in sorted(must[key] & group)
            if key in _reach(must, other)
        )
        order = tuple(
            f"waits for {refs[other].removeprefix('pr:')} to merge{map_sentence_to_quote(said.get(other))}"
            for other in sorted(must[key] & group)
            if key not in _reach(must, other)
        )
        stack = (f"stacked on {pr.stack_parent.removeprefix('pr:')}, which merges first",) if pr.stack_parent else ()
        found[pr.ref] = Dependencies(
            (*pr.preconditions, *stack, *cycle, *map_states_to_blockers(strict, skipped, states, said)),
            order,
            tuple(sorted(refs[other] for other in group)),
            tuple(
                (refs[other], map_said_to_sibling_quote(pr.ref, quote))
                for other in sorted(group)
                if (quote := said_with.get((key, other)) or said_with.get((other, key)) or first_said.get(other))
            ),
        )
    return found


def map_pairs_to_sibling_groups(
    said_with: set[tuple[str, str]], must: dict[str, set[str]], stacked: dict[str, set[str]]
) -> dict[str, set[str]]:
    """PR to the PRs linked to it by a chain of pairs; only PRs in a pair are keys. A pair: one body says the two go
    together (one side is enough: it says so for both), or each says it merges after the other, a cycle the group
    names. A PR stacked on another is no pair with it: the stack gives their order."""
    edges = said_with | {(key, other) for key, others in must.items() for other in others if key in must.get(other, ())}
    pairs: dict[str, set[str]] = {}
    for key, other in edges:
        if key != other and other in must and other not in stacked[key] and key not in stacked[other]:
            pairs.setdefault(key, set()).add(other)
            pairs.setdefault(other, set()).add(key)
    groups: dict[str, set[str]] = {}
    for key, linked in pairs.items():
        if linked and key not in groups:
            group = _reach(pairs, key) | {key}
            groups.update(dict.fromkeys(group, group))
    return groups


def map_said_to_sibling_quote(ref: str, said: tuple[str, str]) -> str:
    """Which body to edit, when two PRs that should not go together are held as siblings."""
    where, sentence = said
    return (
        f' (its body says: "{sentence}")'
        if where == ref
        else f' ({where.removeprefix("pr:")}\'s body says: "{sentence}")'
    )


def _reach(edges: dict[str, set[str]], start: str) -> set[str]:
    found: set[str] = set()
    todo = list(edges.get(start, ()))
    while todo:
        key = todo.pop()
        if key not in found:
            found.add(key)
            todo.extend(edges.get(key, ()))
    return found


def _map_ref_to_key(ref: str) -> str:
    return ref.removeprefix("pr:").casefold()


def list_stacked_on(children: dict[str, list[str]], ref: str) -> set[str]:
    """owner/repo#N, lowercase, of every PR stacked on `ref`, however deep."""
    return {child.removeprefix("pr:") for child in _reach({k: set(v) for k, v in children.items()}, ref)}


def list_approved_prs_stacked_on(conn: sqlite3.Connection, ref: str) -> list[int]:
    """The open PRs directly on top of it that a colleague approved; the review bot's approval or a waiver does not
    count, as for the PR itself."""
    rows = conn.execute(
        "SELECT number, approved_by FROM review_prs WHERE closed_at IS NULL AND lower(stack_parent) = lower(?)", (ref,)
    ).fetchall()
    return [int(row["number"]) for row in rows if json.loads(str(row["approved_by"] or "[]"))]


def map_ref_to_stack_note(conn: sqlite3.Connection, ref: str) -> str:
    """Added to a message that names gh pr merge, the wrong command once a GitHub stack is to land together; empty
    while no PR on top of it is approved."""
    if not list_approved_prs_stacked_on(conn, ref):
        return ""
    return (
        " An approved PR is stacked on it. If they are one GitHub stack, bridge does not merge it by itself and "
        "gh pr merge is not for it: land them together with gh stack merge <the last PR to merge>."
    )


def store_dependencies(conn: sqlite3.Connection, dependencies: dict[str, Dependencies]) -> None:
    conn.executemany(
        "UPDATE review_prs SET dep_blockers = ?, sibling_waits = ?, siblings = ?, sibling_quotes = ? WHERE ref = ?",
        [
            (json.dumps(d.blockers) if d.blockers else None, json.dumps(d.sibling_waits) if d.sibling_waits else None,
             json.dumps(d.siblings), json.dumps(dict(d.sibling_quotes)), ref)
            for ref, d in dependencies.items()
        ],
    )  # fmt: skip
