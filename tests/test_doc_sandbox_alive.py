import argparse
from dataclasses import replace
from pathlib import Path

import pytest
from test_doc_screen import CONFIG as BASE_CONFIG
from test_review_doc_check import make_doc_with_extra
from test_reviews import setup_pr

from bridge import sandbox_card
from bridge.cli_guild import cmd_review_doc
from bridge.review_worktree import DocError

CONFIG = replace(BASE_CONFIG, sandbox_app_url="https://pr-{number}.sandbox.example.test/")


def probe_stub(monkeypatch: pytest.MonkeyPatch, answering: set[str]) -> list[str]:
    probed: list[str] = []

    def alive(url: str) -> bool:
        probed.append(url)
        return url in answering

    monkeypatch.setattr(sandbox_card, "is_sandbox_alive", alive)
    return probed


def write_doc(tmp_path: Path, body: str) -> Path:
    doc = tmp_path / "doc.html"
    doc.write_text(f"<p>{body}</p>")
    return doc


def test_a_cited_sandbox_that_does_not_answer_is_refused_by_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed = probe_stub(monkeypatch, {"https://pr-8.sandbox.example.test/"})
    doc = write_doc(
        tmp_path,
        '<a href="https://pr-7.sandbox.example.test/x">one</a> and <a href="https://pr-7.sandbox.example.test/y">two</a>'
        ' and <a href="https://pr-8.sandbox.example.test/">three</a>',
    )
    with pytest.raises(DocError, match=r"pr-7\.sandbox\.example\.test/\. Remove the claim, or bring the sandbox back"):
        cmd_review_doc(argparse.Namespace(pr="Org/app#7", file=str(doc), no_video=None), setup_pr(tmp_path), CONFIG)
    assert sorted(probed) == ["https://pr-7.sandbox.example.test/", "https://pr-8.sandbox.example.test/"]


def test_no_probe_without_a_cited_sandbox_or_a_usable_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    probed = probe_stub(monkeypatch, set())
    other = '<a href="https://pr-7.sandbox.other.test/">elsewhere</a>'
    assert sandbox_card.find_dead_sandbox_claims(f"<p>{other} plain text</p>", CONFIG) == ([], 0, 0)
    cited = '<a href="https://pr-7.sandbox.example.test/">x</a>'
    for pattern in ("", "https://sandbox.example.test/app"):
        assert sandbox_card.find_dead_sandbox_claims(cited, replace(CONFIG, sandbox_app_url=pattern)) == ([], 0, 0)
    assert probed == []


def test_probing_stops_after_three_dead_and_says_how_many_were_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed = probe_stub(monkeypatch, set())
    links = "".join(f'<a href="https://pr-{n}.sandbox.example.test/">{n}</a>' for n in range(1, 6))
    doc = write_doc(tmp_path, links)
    with pytest.raises(DocError, match=r"^pr:Org/app#7: .*\(checked 3 of 5 cited sandboxes\)\. Remove the claim"):
        cmd_review_doc(argparse.Namespace(pr="Org/app#7", file=str(doc), no_video=None), setup_pr(tmp_path), CONFIG)
    assert len(probed) == 3


def test_probing_stops_when_the_time_budget_is_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    probed = probe_stub(monkeypatch, {"https://pr-1.sandbox.example.test/"})
    ticks = iter([0.0, 0.0, 20.0, 20.0])
    monkeypatch.setattr(sandbox_card.time, "monotonic", lambda: next(ticks))
    links = "".join(f'<a href="https://pr-{n}.sandbox.example.test/">{n}</a>' for n in (1, 2))
    assert sandbox_card.find_dead_sandbox_claims(links, CONFIG) == ([], 1, 2)
    assert probed == ["https://pr-1.sandbox.example.test/"]


def test_a_doc_whose_cited_sandbox_answers_is_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    probe_stub(monkeypatch, {"https://pr-7.sandbox.example.test/"})
    doc = tmp_path / "doc.html"
    doc.write_bytes(make_doc_with_extra('<p><a href="https://pr-7.sandbox.example.test/x">sandbox</a></p>'))
    args = argparse.Namespace(pr="Org/app#7", file=str(doc), no_video=None)
    assert cmd_review_doc(args, setup_pr(tmp_path), CONFIG) == 0
    assert "document registered" in capsys.readouterr().out


def test_registering_a_large_pr_doc_that_names_no_review_warns_it_stays_out_of_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    conn.execute("UPDATE review_prs SET loc = 5000")
    doc = tmp_path / "doc.html"
    doc.write_bytes(make_doc_with_extra(""))
    config = replace(CONFIG, required_reviews=("Codex", "Gemini"))
    assert cmd_review_doc(argparse.Namespace(pr="Org/app#7", file=str(doc), no_video=None), conn, config) == 0
    assert "stays out of" in (err := capsys.readouterr().err) and "Gemini review missing" in err
