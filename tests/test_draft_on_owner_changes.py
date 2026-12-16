import argparse
from dataclasses import replace
from pathlib import Path

import pytest

from bridge import cli_asks
from bridge.asks import Actor, add_ask
from bridge.config import Config
from bridge.db import connect, transaction

URL = "https://github.com/Acme/web/pull/12"
CONFIG = Config(owner_name="Sam", draft_on_owner_changes=True, pr_short_names={"w": "Acme/web"})
LEAD = Actor("alex", "conv-l", "lead")


@pytest.mark.parametrize(
    ("words", "drafted"),
    [
        (f"The button in {URL} is off", True),
        ("Fix the button in web#12", True),
        ("Fix the button in w#12", True),
        ("Fix the button in Other/web#12 and web#120", False),
    ],
)
def test_starting_an_ask_that_names_a_ready_pr_drafts_it_once(
    words: str, drafted: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh_calls: list[list[str]] = []
    monkeypatch.setattr(cli_asks, "run_gh", gh_calls.append)

    def return_lead(*_: object) -> Actor:
        return LEAD

    monkeypatch.setattr(cli_asks, "current_actor", return_lead)
    conn = connect(tmp_path / "t.db")
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO review_prs (ref, repo, number, title, url, draft, head, head_oid, base, loc, updated_at,
                                    first_seen_at, fetched_at)
            VALUES ('pr:Acme/web#12', 'Acme/web', 12, 'T', ?, 0, 'h', 'c', 'main', 1, '', 0, 0)
            """,
            (URL,),
        )
        ask = add_ask(conn, "alex", "alex", words, "chat", [], 1000)
    args = argparse.Namespace(id=ask.id)

    assert cli_asks.cmd_ask_start(args, conn, replace(CONFIG, draft_on_owner_changes=False)) == 0
    assert gh_calls == []
    cli_asks.draft_named_prs(conn, CONFIG, ask)
    conn.execute("UPDATE review_prs SET draft = 0")
    cli_asks.draft_named_prs(conn, CONFIG, ask)

    assert gh_calls == ([["pr", "ready", "12", "-R", "Acme/web", "--undo"]] if drafted else [])
    told = f"{URL} is back to draft: Sam asked for changes. Mark it ready again when they are done."
    assert capsys.readouterr().out.count(told) == int(drafted)
