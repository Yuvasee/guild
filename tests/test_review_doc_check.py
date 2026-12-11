import dataclasses
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from test_review_worktree import NOW, REVIEWS_CONFIG
from test_reviews import REF, setup_pr

from bridge import review_doc_check
from bridge.config import Config, map_toml_to_config
from bridge.db import transaction
from bridge.review_doc_check import (
    PlainLimits,
    count_changed_lines,
    find_doc_problems,
    list_changed_files,
    read_reader_rounds,
    record_reader_round,
)
from bridge.review_worktree import (
    DocError,
    read_registered_doc,
    register_doc,
    warn_lost_fixes,
)

WHERE = """
<h2>Where to look</h2>
<p>Worktree: <code>~/wt/app-7</code>.</p>
<ol>
<li><a href="#"><code>src/app/run.py</code></a> - <code>start</code>, then the retry loop.</li>
<li><code>src/app/store.py:40-52</code> - the new column.</li>
</ol>
<table><tr><th>File</th><th>What</th></tr>
<tr><td><code>tests/test_run.py</code></td><td>the retry tests</td></tr></table>
"""


PASSED = "<p>First reader with the reader profile: passed.</p>"
STORY = (
    "<h2>User story</h2><p>A support agent answers a refund ticket.</p><ol>"
    "<li>Today: they open the order. After: the same.</li>"
    "<li>Today: the refund button errors. After: it is greyed out with a reason.</li>"
    "<li>Today: they ask a colleague. After: they read the reason and move on.</li></ol>"
)


COUNTS = "<p>Lines changed: 940 production \u00b7 1,430 tests</p>"
OLD_STRIP = '<dl class="verdict"><dt>Type</dt><dd>New feature</dd></dl>'


def top(kind: str = "New feature") -> str:
    """What goes before In short, the PR's type with it."""
    return f'<meta name="pr-type" content="{kind}">{COUNTS}'


CLOSE = "<h2>What else could break</h2><p>Reuse: no existing helper looks alike.</p>"
CHECKS = (
    "<h2>Checks</h2><details><summary>All pass, 2 reviews, 0 open</summary>"
    f"<h3>Tests</h3><h3>Reviews</h3><p>Codex, Claude</p><h3>Verified and not verified</h3>{PASSED}</details>"
)


def make_doc(where: str = WHERE, first: str = "In short", last: str = "", kind: str = "New feature") -> bytes:
    sections = ["What changes and why", "How it works", "Costs and risks"]
    body = f"<h2>{first}</h2><p>text</p>{STORY}" + "".join(f"<h2>{title}</h2><p>text</p>" for title in sections)
    return f"<html><body>{top(kind)}{body}{CLOSE}{where}{CHECKS}{last}</body></html>".encode()


CLEAN_ROUND: list[tuple[int, list[str], str, int | None]] = [(1, [], "right", 0)]
DEFAULTS = Config()
LIMITS = PlainLimits(
    DEFAULTS.doc_in_short_max_bullets,
    DEFAULTS.doc_bullet_max_words,
    DEFAULTS.doc_sentence_max_words,
    DEFAULTS.doc_visible_max_words,
)


def problems(page: bytes, reviewed: bool = False, files: frozenset[str] | None = None) -> list[str]:
    return find_doc_problems(page, reviewed, "Sam", files, LIMITS, "main", CLEAN_ROUND)


FILES = frozenset({"src", "src/app", "src/app/run.py", "src/app/store.py", "tests", "tests/test_run.py"})
SINCE = "<h2>Changes since the last review</h2><details class='item'><summary>update</summary></details>"


def test_a_doc_in_the_specs_order_with_full_paths_passes() -> None:
    assert problems(make_doc(), files=FILES) == []
    assert problems(make_doc(last=SINCE), reviewed=True, files=FILES) == []


def test_the_doc_opens_with_in_short() -> None:
    assert problems(make_doc(first="Why")) == [
        "its first h2 is 'Why'; it opens with 'In short', with only the title, the line counts and You decide before it"
    ]
    assert (
        problems(top().encode() + b"<h1>Doc</h1><p>no sections</p>")[0]
        == "it has no h2 headings; it opens with the h2 'In short'"
    )
    hidden = b"<script>document.write('<h2>Top</h2>')</script>" + make_doc()
    assert problems(hidden) == [], "a heading inside a script is not the doc's"


def test_changes_since_the_last_review_waits_for_the_owners_review_and_comes_last() -> None:
    (refused,) = problems(make_doc(last=SINCE))
    assert "Sam has not reviewed this PR yet" in refused
    early = make_doc(last=SINCE).replace(SINCE.encode(), b"").replace(b"<h2>How", SINCE.encode() + b"<h2>How")
    assert problems(early, reviewed=True) == [
        "'How it works' comes after 'Changes since the last review', which is always the last h2"
    ]
    assert problems(make_doc(last=SINCE + SINCE), reviewed=True) == [
        "'Changes since the last review' is there 2 times; it is one section, the last h2"
    ]
    top = make_doc(first="Since the last review: 4 November")
    assert len(problems(top, reviewed=True)) == 2, "not first, and not last"


def test_where_to_look_names_each_file_once_by_its_path_from_the_repo_root() -> None:
    twice = WHERE.replace("tests/test_run.py", "src/app/store.py:90")
    assert problems(make_doc(twice)) == ["Where to look has src/app/store.py in 2 rows; one row per file"]
    for path in ("/srv/app/x.py", "~/wt/app-7", "./x.py", "../x.py", ".../app/x.py", "…/x.py", "src/../../x.py"):
        (refused,) = problems(make_doc(WHERE.replace("tests/test_run.py", path)))
        assert refused.startswith(f"Where to look has a row for {path}, which is not a path from the repo root")
    worktree_row = WHERE.replace(
        "<p>Worktree: <code>~/wt/app-7</code>.</p>", "<ul><li><code>~/wt/app-7</code></li></ul>"
    )
    assert len(problems(make_doc(worktree_row))) == 1, "the worktree path in a row instead of a paragraph"


def test_markup_a_browser_shows_is_read_as_it_shows_it(monkeypatch: pytest.MonkeyPatch) -> None:
    story = STORY.encode() + f"<h2>Where to look</h2><h2>Checks</h2><h3>Verified</h3>{PASSED}".encode()
    docs = top("Docs only").encode()
    assert len(problems(docs + b"<h2>Why<h2>In short</h2>" + story)) == 2, "a heading left open ends at the next one"
    since = docs + b"<h2>In short</h2>" + story + b"<h2>Changes since the last review"
    assert len(problems(since)) == 1, "or at the end"
    unclosed = make_doc(WHERE.replace("<code>tests/test_run.py</code>", "<code>tests/missing.py"))
    assert len(problems(unclosed, files=FILES)) == 1, "a code left open ends with its row"
    nested = "<ul><li><code>src/app</code><ul><li>Check retries.</li></ul> then <code>retry()</code>.</li></ul>"
    assert problems(make_doc(WHERE + nested), files=FILES) == [], "the outer row already has its path"
    example = "<textarea><h2>Changes since the last review</h2></textarea><h2>Changes since startup</h2>"
    assert problems(make_doc(last=example)) == [], "a textarea's text and an app's own changes are not that section"

    def refuse(self: object, data: str) -> None:
        raise AssertionError("unknown status keyword 'bogus' in marked section")

    # Python 3.13.11 reads '<![bogus]>' as a comment where 3.13.3 raised; the error stands in for any it still raises.
    monkeypatch.setattr("bridge.review_doc_check._DocOutline.unknown_decl", refuse)
    monkeypatch.setattr("bridge.review_doc_check._DocOutline.handle_comment", refuse)
    assert problems(b"<h2>In short</h2>" + STORY.encode() + b"<![bogus]>")[0].startswith(
        "its HTML cannot be read past line 1"
    )


def test_a_path_the_commit_lacks_is_refused_and_without_the_commit_nothing_is_looked_up() -> None:
    bare = make_doc(WHERE.replace("src/app/run.py", "run.py"))
    (refused,) = problems(bare, files=FILES)
    assert refused.startswith("Where to look has a row for run.py, which is no file or folder at the commit")
    assert problems(bare, files=None) == []
    other_sections = make_doc().replace(b"<p>text</p>", b"<ul><li><code>run.py</code></li></ul>")
    assert problems(other_sections, files=FILES) == [], "rows are read from Where to look only"


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_worktree(root: Path) -> tuple[Path, str]:
    """A worktree still at the first commit, whose repo has the second, which adds tests/test_run.py."""
    path = root / "wt"
    (path / "src" / "app").mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.email", "t@e", cwd=path)
    git("config", "user.name", "t", cwd=path)
    for name in ("run.py", "store.py"):
        (path / "src" / "app" / name).write_text("x = 1\n")
    git("add", ".", cwd=path)
    git("commit", "-qm", "one", cwd=path)
    (path / "tests").mkdir()
    (path / "tests" / "test_run.py").write_text("x = 2\n")
    git("add", ".", cwd=path)
    git("commit", "-qm", "two", cwd=path)
    second = git("rev-parse", "HEAD", cwd=path)
    git("checkout", "-q", "HEAD~1", cwd=path)
    return path, second


def register(conn: sqlite3.Connection, tmp_path: Path, page: bytes) -> None:
    source = tmp_path / "doc.html"
    source.write_bytes(page)
    if not source.with_name("doc.html" + review_doc_check.ROUNDS_SUFFIX).exists():
        record_reader_round(str(source), 1, [], "right", 0)
    with transaction(conn):
        register_doc(conn, REVIEWS_CONFIG, REF, source, NOW)


def test_registration_checks_paths_at_the_docs_commit_in_the_review_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    worktree, second = make_worktree(tmp_path)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET wt_path = ?", (str(worktree),))
    marked = make_doc().replace(b"<html>", f'<html><head><meta name="pr-head" content="{second}"></head>'.encode())
    register(conn, tmp_path, marked)
    assert read_registered_doc(conn, "Org/app", 7) == marked, "the checkout lags, the commit has the file"
    with pytest.raises(DocError) as refused:
        register(conn, tmp_path, marked.replace(b"src/app/run.py", b"run.py"))
    assert "run.py, which is no file or folder" in str(refused.value)
    unknown = marked.replace(second.encode(), b"0" * 40)
    register(conn, tmp_path, unknown.replace(b"src/app/run.py", b"run.py"))
    assert read_registered_doc(conn, "Org/app", 7) != marked, "a commit the repo lacks: paths are not looked up"


def test_a_refused_doc_lists_every_problem_names_the_spec_and_is_not_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    bad = make_doc(WHERE.replace("tests/test_run.py", "~/x.py"), first="Why", last=SINCE)
    with pytest.raises(DocError) as refused:
        register(conn, tmp_path, bad)
    message = str(refused.value)
    assert message.startswith(f"{REF}: the doc was not registered, as ~/.claude/skills/bridge/review-doc.md asks:")
    assert message.count("\n- ") == 3 and "'Why'" in message and "~/x.py" in message
    assert read_registered_doc(conn, "Org/app", 7) is None
    register(conn, tmp_path, make_doc())
    with pytest.raises(DocError):
        register(conn, tmp_path, bad)
    assert read_registered_doc(conn, "Org/app", 7) == make_doc(), "a refused update keeps the doc registered before"
    with transaction(conn):
        conn.execute("UPDATE review_prs SET owner_reviewed_at = ?", (NOW,))
    register(conn, tmp_path, make_doc(last=SINCE))
    assert read_registered_doc(conn, "Org/app", 7) == make_doc(last=SINCE), "after the owner's review, and last"


def steps(count: int, tag: str = "ol") -> str:
    return f"<h2>User story</h2><{tag}>" + "".join(f"<li>Step {n}.</li>" for n in range(count)) + f"</{tag}>"


def make_top(
    short: str, changes: str = "<p>One plain line.</p>", verified: str = PASSED, story: str = steps(3)
) -> bytes:
    rest = "<h2>How it works</h2><p>" + "word " * 60 + "ends here.</p><h2>Costs and risks</h2>"
    return (
        f"<html><body><h1>Title</h1>{top()}<p>{'lead ' * 40}</p><h2>In short</h2>{short}{story}"
        f"<h2>What changes and why</h2>{changes}{rest}{CLOSE}<h2>Where to look</h2><h2>Checks</h2><h3>Verified</h3>"
        f"{verified}</body></html>"
    ).encode()


def words(count: int, end: str = ".") -> str:
    return " ".join(["Alpha", *["beta"] * (count - 1)]) + end


def bullets(*sizes: int) -> str:
    return "<ul>" + "".join(f"<li>{words(size)}</li>" for size in sizes) + "</ul>"


def test_in_short_holds_at_most_five_bullets_of_at_most_25_words() -> None:
    assert problems(make_top(bullets(25, 25, 25, 25, 25))) == []
    assert problems(make_top(bullets(5, 5, 5, 5, 5, 5))) == ["In short has 6 bullets; at most 5"]
    (refused,) = problems(make_top(bullets(5, 26)))
    assert refused.startswith('an In short bullet has 26 words, over 25; keep the point and fold the rest: "Alpha')
    nested = "<ul><li>Short point.<ul><li>" + words(30) + "</li></ul></li><li>Second.</li></ul>"
    (nested_refused,) = problems(make_top(nested))
    assert "bullet has 32 words" in nested_refused, "a nested list is part of its bullet, and not a bullet itself"
    folded = "<ul><li>Short point.<details><summary>Why</summary>" + words(80) + "</details></li></ul>"
    assert problems(make_top(folded)) == [], "a fold's body is not read"


def test_no_sentence_above_the_folds_runs_over_30_words() -> None:
    assert problems(make_top("<p>" + words(30) + " " + words(30) + "</p>")) == []
    (refused,) = problems(make_top("<p>Fine.</p>", "<p>" + words(31) + "</p>"))
    assert refused.startswith('a sentence above the folds has 31 words, over 30; split it or fold it: "Alpha')
    hidden = (
        "<details class='item'><summary>Short summary, D1</summary><p>" + words(60) + "</p></details>"
        "<pre>" + words(60) + "</pre><svg><text>" + words(60) + "</text></svg>"
        "<p>" + words(29, "") + ' <span class="mark observed">observed</span></p>'
    )
    assert problems(make_top("<p>Fine.</p>", hidden)) == [], "folds, code blocks, diagrams and marks are not read"
    (summary,) = problems(make_top("<p>Fine.</p>", "<details><summary>" + words(31) + "</summary></details>"))
    assert "31 words" in summary, "a fold's summary line shows"
    (opened,) = problems(
        make_top("<p>Fine.</p>", "<details open><summary>S</summary><p>" + words(31) + "</p></details>")
    )
    assert "31 words" in opened, "an open fold shows all it holds"
    cells = "<table><tr><td>" + words(20) + "</td><td>" + words(20) + "</td></tr></table>"
    assert problems(make_top("<p>Fine.</p>", cells)) == [], "each table cell is its own block"
    identifier = "<p>" + words(16) + " bridge_cli now " + words(14) + "</p>"
    assert problems(make_top("<p>Fine.</p>", identifier)) == [], "a sentence may start with a lowercase name"
    broken = "<p>" + words(16, "") + "<br>" + words(15) + "</p>"
    assert len(problems(make_top("<p>Fine.</p>", broken))) == 1, "a line break does not end a sentence"
    folded_heading = "<details><summary>More</summary><h2>Background</h2></details><p>" + words(31) + "</p>"
    assert len(problems(make_top(folded_heading))) == 1, "a heading in a fold starts no section"
    unclosed = (
        top("Docs only").encode()
        + b"<h2>In short"
        + STORY.encode()
        + b"<h2>What changes and why</h2><p>"
        + words(31).encode()
        + b"</p>"
    ) + f"<h2>Where to look</h2><h2>Checks</h2><h3>Verified</h3>{PASSED}".encode()
    assert len(problems(unclosed)) == 1, "a heading left open ends at the next one"
    abbreviations = "<p>Seen in docs, e.g. Alpha and Beta, vs. Gamma, and " + words(22) + "</p>"
    assert len(problems(make_top("<p>Fine.</p>", abbreviations))) == 1, "e.g. and vs. end no sentence"


def test_the_limits_come_from_config() -> None:
    page = make_top(bullets(8, 8, 8), "<p>" + words(12) + "</p>")
    assert problems(page) == []
    strict = PlainLimits(bullets=2, bullet_words=7, sentence_words=10, visible_words=150)
    assert [
        line.split(";")[0].split(",")[0]
        for line in find_doc_problems(page, False, "Sam", None, strict, "main", CLEAN_ROUND)
    ] == [
        "In short has 3 bullets",
        "an In short bullet has 8 words",
        "an In short bullet has 8 words",
        "an In short bullet has 8 words",
        "a sentence above the folds has 12 words",
        "it shows 187 words before anything is opened (Fields left out)",
    ]
    assert map_toml_to_config({"doc_visible_max_words": 600}).doc_visible_max_words == 600


def test_a_doc_whose_first_reader_did_not_pass_is_refused() -> None:
    assert problems(make_top("<p>x.</p>")) == []
    (refused,) = problems(make_top("<p>x.</p>", verified="<p>Unit tests pass. A reader read it.</p>"))
    assert refused.startswith("Checks does not say the first reader (with the reader profile) passed")
    assert "the diff, and explains back what changes and why" in refused
    assert len(problems(make_top("<p>x.</p>", verified="<p>The first reader did not pass.</p>"))) == 1
    cells = "<table><tr><td>First reader</td><td>passed</td></tr></table>"
    assert problems(make_top("<p>x.</p>", verified=cells)) == []


NAMING_PASSED = "<p>Naming check: passed; renamed <code>walk</code> to <code>read_all_rows</code>.</p>"


def test_where_the_install_asks_a_doc_without_the_naming_check_line_under_checks_is_refused() -> None:
    def naming(page: bytes) -> list[str]:
        return find_doc_problems(page, False, "Sam", None, LIMITS, "main", CLEAN_ROUND, naming_check=True)

    assert problems(make_top("<p>x.</p>")) == [], "off by default"
    (refused,) = naming(make_top("<p>x.</p>"))
    assert refused.startswith("Checks does not say 'naming check: passed'")
    assert naming(make_top("<p>x.</p>", verified=PASSED + NAMING_PASSED)) == []
    assert naming(make_doc(last=NAMING_PASSED)) == [], "anywhere in Checks, folds included"
    assert len(naming(make_top(f"<p>x.</p>{NAMING_PASSED}"))) == 1, "In short is not Checks"
    assert map_toml_to_config({"doc_naming_check": True}).doc_naming_check


def test_registration_and_the_lone_script_ask_for_the_naming_check_line_where_the_install_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    source = tmp_path / "doc.html"
    record_reader_round(str(source), 1, [], "right", 0)
    naming_config = dataclasses.replace(REVIEWS_CONFIG, doc_naming_check=True)
    source.write_bytes(make_doc())
    with pytest.raises(DocError, match="naming check: passed"), transaction(conn):
        register_doc(conn, naming_config, REF, source, NOW)
    with transaction(conn):
        register_doc(conn, REVIEWS_CONFIG, REF, source, NOW)
    source.write_bytes(make_doc(last=NAMING_PASSED))
    with transaction(conn):
        register_doc(conn, naming_config, REF, source, NOW)
    config_file = tmp_path / "config.toml"
    config_file.write_text("doc_naming_check = true\n")
    monkeypatch.setenv("BRIDGE_CONFIG", str(config_file))
    done = run_standalone(tmp_path, make_doc(), "--pr", "7")
    assert done.returncode == 1 and "naming check: passed" in done.stdout


def test_the_limits_must_be_at_least_one() -> None:
    assert map_toml_to_config({"doc_sentence_max_words": 40}).doc_sentence_max_words == 40
    with pytest.raises(ValueError, match="doc_sentence_max_words must be at least 1"):
        map_toml_to_config({"doc_sentence_max_words": 0})


def test_a_user_story_is_optional_and_one_that_is_there_has_three_numbered_steps_right_after_in_short() -> None:
    assert problems(make_top("<p>Fine.</p>", story=steps(3))) == []
    assert problems(make_top("<p>Fine.</p>", story="")) == [], "a PR no person meets differently has no story"
    (short,) = problems(make_top("<p>Fine.</p>", story=steps(2)))
    assert short.startswith("'User story' has 2 numbered steps; at least 3")
    late = make_top("<p>Fine.</p>", story="").replace(
        b"<h2>How it works</h2>", steps(3).encode() + b"<h2>How it works</h2>"
    )
    assert problems(late) == ["'User story' comes after 'What changes and why'; it is the h2 right after 'In short'"]


def test_only_visible_top_level_items_of_a_numbered_list_count_as_steps() -> None:
    (bulleted,) = problems(make_top("<p>Fine.</p>", story=steps(3, "ul")))
    assert "has 0 numbered steps" in bulleted
    nested = "<h2>User story</h2><ol><li>One.<ol><li>a</li><li>b</li></ol></li><li>Two.</li></ol>"
    assert "has 2 numbered steps" in problems(make_top("<p>Fine.</p>", story=nested))[0]
    folded = "<h2>User story</h2><details><summary>Steps</summary>" + steps(3)[19:] + "</details>"
    assert "has 0 numbered steps" in problems(make_top("<p>Fine.</p>", story=folded))[0]
    assert problems(make_top("<p>Fine.</p>", story=folded.replace("<details>", "<details open>"))) == []
    hidden = "<details><summary>More</summary>" + steps(3) + "</details>"
    assert problems(make_top("<p>Fine.</p>", story=hidden)) == [
        "'User story' is inside a fold; it is a visible h2, right after 'In short'"
    ]


def test_without_a_user_story_what_changes_and_why_keeps_the_plain_doc_limits() -> None:
    (refused,) = problems(make_top("<p>Fine.</p>", "<p>" + words(31) + "</p>", story=""))
    assert refused.startswith("a sentence above the folds has 31 words")


def test_the_user_storys_sentences_keep_the_plain_doc_limits() -> None:
    long_step = "<h2>User story</h2><ol><li>" + words(31) + "</li><li>Two.</li><li>Three.</li></ol>"
    (refused,) = problems(make_top("<p>Fine.</p>", story=long_step))
    assert refused.startswith("a sentence above the folds has 31 words")


FIELD = (
    '<details class="field" data-status="{}"><summary><span class="field-name">refund_reason</span></summary>'
    "<dl><dt>What it is</dt><dd>Why the order was refunded.</dd><dt>Who writes, who reads</dt><dd>form, report</dd>"
    "<dt>Limits</dt><dd>text</dd><dt>Example</dt><dd>arrived damaged</dd></dl></details>"
)
CARDS = (
    '<h2>Fields</h2><section class="fields"><details class="fields-group" open><summary><code>OrderOut</code>'
    '</summary><div class="fields-list">{}</div></details></section>'
)


def test_fields_written_as_cards_with_a_status_each_pass() -> None:
    fields = "".join(FIELD.format(status) for status in ("new", "changed", "removed"))
    assert problems(make_doc(last=CARDS.format(fields)), files=FILES) == []
    readers = "<h2>Fields</h2><table><tr><th>Reader</th><th>Reads</th></tr></table>" + CARDS.format(FIELD.format("new"))
    assert problems(make_doc(last=readers), files=FILES) == [], "a table that lists no fields may stay"
    later = "<h2>How it works</h2><table><tr><th>Field</th><th>Meaning</th></tr></table>"
    assert problems(make_doc(last=later), files=FILES) == [], "only Fields is held to cards"


def test_fields_as_a_table_is_refused_naming_the_cards() -> None:
    table = "<h2>3. Fields</h2><table><tr><th>Field<th>What it is<th>Example<tr><td>mode<td>how<td>fast</table>"

    assert problems(make_doc(last=table), files=FILES) == [
        'Fields has 1 table(s) of fields; write them as cards: <section class="fields">, a <details '
        'class="fields-group"> per model titled by its code name, a <details class="field" '
        'data-status="new|changed|removed"> per field with a <dl> (review-doc.md, Fields)'
    ]
    folded = f"<details><summary>More</summary>{table}</details>"
    assert problems(make_doc(last=folded), files=FILES)[0].startswith("Fields has 1 table(s) of fields; write")


def test_each_field_says_whether_it_is_new_changed_or_removed() -> None:
    fields = FIELD.format("new") + FIELD.format("renamed") + FIELD.replace(' data-status="{}"', "")

    assert problems(make_doc(last=CARDS.format(fields)), files=FILES) == [
        "Fields has 2 field(s) with no data-status new, changed or removed (refund_reason, refund_reason); write "
        "each from the diff"
    ]


def test_each_field_says_what_it_is_why_its_limits_and_an_example() -> None:
    bare = FIELD.format("new").replace("<dt>Example</dt><dd>arrived damaged</dd>", "")

    loose = FIELD.format("new").replace("</dt>", "").replace("</dd>", "")
    assert problems(make_doc(last=CARDS.format(loose)), files=FILES) == [], "dt and dd may leave out their end tags"
    assert problems(make_doc(last=CARDS.format(bare)), files=FILES) == [
        "Fields has 1 field(s) whose <dl> lacks a part (refund_reason: no Example); each says what it "
        "is, why it is needed (who writes, who reads), its limits and a realistic example, a <dt> each"
    ]


def test_a_review_doc_names_only_its_own_pr_and_keeps_the_rest_in_its_footer() -> None:
    page = make_doc(last="<p>PR #7, built on #5.</p>").decode()

    assert review_doc_check.find_other_pr_problems(page, 7) == [
        "it names other PRs outside its footer (#5); a review doc names only its own PR #7: say what each is in words "
        "(the verify stage, a later PR) and put the numbers in one <footer> line at the bottom (Built on: …); a "
        "number that is not a PR (a run, as the product shows it) goes in <code>"
    ]
    footer = make_doc(last="<p>PR #7, built on the scan reads.</p><footer><p>Built on: #5, #6.</p></footer>").decode()
    assert review_doc_check.find_other_pr_problems(footer, 7) == []
    linked = '<p>See <a href="https://github.com/Org/app/pull/9">the verify stage</a>.</p>'
    assert "(Org/app#9)" in review_doc_check.find_other_pr_problems(make_doc(last=linked).decode(), 7)[0]
    qualified = make_doc(last="<p>Built on acme/app#5, after acme/web#7.</p>").decode()
    assert "(acme/app#5, acme/web#7)" in review_doc_check.find_other_pr_problems(qualified, 7, "acme/app")[0]
    own = make_doc(last='<p>acme/app#7, <a href="https://github.com/acme/app/pull/7">this PR</a>.</p>').decode()
    assert review_doc_check.find_other_pr_problems(own, 7, "acme/app") == []
    for other in (
        "acme/other<strong>#7</strong>",
        "acme/other<wbr>#7",
        '<a href="https://GitHub.com/acme/other/pull/7">x</a>',
        '<a href="https://api.github.com/repos/acme/other/pulls/7">x</a>',
    ):
        assert review_doc_check.find_other_pr_problems(make_doc(last=f"<p>{other}</p>").decode(), 7, "acme/app"), other
    elsewhere = make_doc(last='<p><a href="https://example.com/pull/9">x</a></p>').decode()
    assert review_doc_check.find_other_pr_problems(elsewhere, 7, "acme/app") == [], "not GitHub"
    broken = make_doc(last='<p>Built on #5.</p><a href="http://[">x</a>').decode()
    assert review_doc_check.find_other_pr_problems(broken, 7, "acme/app"), "a broken link leaves the rest checked"
    assert review_doc_check.find_other_pr_problems("<h2>A</h2><![bogus]>", 7) == [], (
        "unreadable markup is refused elsewhere"
    )
    for fine in ("Q#4", "color #1a7f37", "&#35;", "runs <code>#16</code> to <code>#18</code>"):
        assert review_doc_check.find_other_pr_problems(make_doc(last=f"<p>{fine}</p>").decode(), 7) == [], fine


def test_registration_refuses_another_prs_number_outside_the_footer(tmp_path: Path) -> None:
    conn = setup_pr(tmp_path)

    with pytest.raises(DocError, match=r"names other PRs outside its footer \(#5\)"):
        register(conn, tmp_path, make_doc(last="<p>Built on #5.</p>"))
    register(conn, tmp_path, make_doc(last="<footer><p>Built on: #5.</p></footer>"))


def test_a_doc_with_the_old_verdict_strip_is_told_to_remove_it() -> None:
    (refused,) = problems(make_doc().replace(COUNTS.encode(), (OLD_STRIP + COUNTS).encode()))
    assert refused.startswith('it has a verdict strip (<dl class="verdict">); remove it')
    (folded,) = problems(make_doc(where=f"<details><summary>V</summary>{OLD_STRIP}</details>" + WHERE))
    assert folded.startswith("it has a verdict strip"), "anywhere in the doc"


@pytest.mark.parametrize(
    "line",
    [
        "",
        "<p>Lines changed: 940 production</p>",
        "<p>Lines changed: about 900 production \u00b7 400 tests</p>",
        "<p>Lines changed: 940 production \u00b7 430 tests, all passing</p>",
        f"<details><summary>S</summary>{COUNTS}</details>",
    ],
)
def test_the_two_line_counts_come_before_in_short_in_their_form(line: str) -> None:
    assert problems(make_doc().replace(COUNTS.encode(), line.encode())) == [
        "it has no paragraph 'Lines changed: <n> production \u00b7 <n> tests' before 'In short', with the two counts "
        "as numbers"
    ]


def test_the_top_may_hold_a_you_decide_paragraph_and_marked_up_counts() -> None:
    decided = "<p><b>Lines changed:</b> 12 production \u00b7 0 tests</p><p><b>You decide:</b> keep the retry?</p>"
    assert problems(make_doc().replace(COUNTS.encode(), decided.encode())) == []
    later = make_doc().replace(COUNTS.encode(), b"").replace(b"<h2>How it works", COUNTS.encode() + b"<h2>How it works")
    assert problems(later)[0].startswith("it has no paragraph"), "counts further down are not at the top"


def test_the_prs_type_picks_the_sections_it_needs() -> None:
    assert problems(make_doc(kind="Docs only")) == []
    (unknown,) = problems(make_doc(kind="Misc"))
    assert unknown.startswith('its <meta name="pr-type" content="Misc"> names no PR type; use one or two of: model / ')
    assert problems(make_doc(kind="Bug fix")) == ["a bug fix PR has no 'Root cause' h2"]
    root_cause = make_doc(kind="Bug fix", where="<h2>Root cause</h2><p>x</p>" + WHERE)
    assert problems(root_cause) == []
    assert problems(make_doc(kind="Model / contract + enabling")) == [
        "a model / contract PR has no 'Fields' h2",
        "an enabling PR has no 'How this will be used' h2",
        "an enabling PR has no 'Rollout' h2",
    ]
    assert problems(make_doc(kind="Refactor")) == ["a refactor PR has no 'No behaviour change' h2"]
    assert problems(make_doc(kind="Backport")) == ["a backport PR has no 'Differences from the original' h2"]
    no_close = make_doc(kind="Infra / chart").replace(CLOSE.encode(), b"<h2>Rollout</h2><p>x</p>")
    assert problems(no_close) == ["an infra / chart PR has no 'What else could break' h2"]
    no_reuse = make_doc().replace(b"Reuse: no existing helper looks alike.", b"Callers: none.")
    assert problems(no_reuse) == [
        "'What else could break' has no Reuse line: a PR that adds a model, helper or concept names the existing "
        "one closest to it, and whether it was reused or why not"
    ]
    assert problems(make_doc(kind="Refactor").replace(b"Reuse", b"Callers")) == [
        "a refactor PR has no 'No behaviour change' h2"
    ], "only a PR that adds something needs a Reuse line"


def test_tests_reviews_and_verified_sit_folded_under_checks() -> None:
    loose = make_doc().replace(CHECKS.encode(), f"<h2>Tests</h2><h2>Reviews</h2><h2>Verified</h2>{PASSED}".encode())
    assert problems(loose) == [
        "'Tests' is an h2; Tests, Reviews and Verified are h3s inside the folded 'Checks' section",
        "'Reviews' is an h2; Tests, Reviews and Verified are h3s inside the folded 'Checks' section",
        "'Verified' is an h2; Tests, Reviews and Verified are h3s inside the folded 'Checks' section",
        "it has no 'Checks' h2: Tests, Reviews and Verified sit in one fold under it, its summary line the verdict",
    ]


def test_the_visible_layer_has_a_word_budget_that_leaves_fields_out() -> None:
    long_story = "<details open><summary>More</summary>" + ("<p>" + words(20) + "</p>") * 40 + "</details>"
    (refused,) = problems(make_doc(where=long_story + WHERE))
    assert refused.startswith("it shows 9")
    assert "words before anything is opened (Fields left out), over 900; fold detail" in refused
    assert problems(make_doc(where=long_story.replace(" open", "") + WHERE)) == [], (
        "a closed fold's body is not counted"
    )
    field = FIELD.format("new").replace("Why the order was refunded.", words(20))
    assert problems(make_doc(last=CARDS.format(field * 60))) == [], "Fields is reference, uncounted"
    near_limit = "<details open><summary>More</summary>" + ("<p>" + words(20) + "</p>") * 39 + "</details>"
    short_footer = "<footer><p>" + " ".join([words(10)] * 4) + "</p></footer>"
    assert problems(make_doc(where=near_limit + WHERE, last=short_footer)) == [], "a 40-word footer is uncounted"
    long_footer = short_footer.replace("</p>", " " + words(10) + "</p>")
    (refused,) = problems(make_doc(where=near_limit + WHERE, last=long_footer))
    assert "words before anything is opened" in refused, "a longer footer counts like any text"


def test_a_folds_summary_starts_with_the_point_not_an_id() -> None:
    fold = "<details class='item'><summary>{}</summary><p>body</p></details>"
    ids = "".join(fold.format(f"D{n}. Metrics capped at 12") for n in range(1, 6))
    assert problems(make_doc(where=ids + WHERE)) == [
        "5 fold summaries start with an id (D1., D2., D3., D4., …); start each with its point, the id after it if kept"
    ]
    for fine in ("Metrics capped at 12 (D3)", "S3 bucket kept", "2. Plan"):
        assert problems(make_doc(where=fold.format(fine) + WHERE)) == [], fine


def test_markup_that_hides_or_breaks_a_part_is_read_as_a_browser_shows_it() -> None:
    page = make_doc()
    only_tests = page.replace(b"<h3>Verified and not verified</h3>" + PASSED.encode(), b"<h3>Verified</h3><p>x</p>")
    only_tests = only_tests.replace(b"<h3>Tests</h3>", b"<h3>Tests</h3>" + PASSED.encode())
    assert problems(only_tests)[0].startswith("Checks does not say the first reader"), "only its Verified part says it"
    reuse_word = page.replace(b"Reuse: no existing helper looks alike.", b"Other services reuse this key.")
    assert problems(reuse_word)[0].startswith("'What else could break' has no Reuse line")
    open_heading = page.replace(CLOSE.encode(), b"<h2>What else could break")
    assert problems(open_heading)[0].startswith("'What else could break' has no Reuse line"), "an unclosed h2"
    titled = page.replace(b"<html>", b"<html><head><title>" + b"word " * 900 + b"</title></head>")
    assert problems(titled) == [], "the page title is not shown in the doc"
    fold = "<details class='item'><summary>{}</summary><p>body</p></details>"
    for refused in ("D3 — Metrics capped", "D100. Metrics capped"):
        assert problems(make_doc(where=fold.format(refused) + WHERE))[0].startswith("1 fold summaries start"), refused


def test_a_folded_fields_is_folded() -> None:
    table = "<table><tr><th>Field</th><th>What</th><th>Why</th><th>Limits</th><th>Example</th></tr></table>"
    folded = f"<details><summary>More</summary><h2>Fields</h2>{table}</details>"
    assert problems(make_doc(kind="Model / contract", last=folded))[0].startswith("Fields has 1 table(s) of fields")
    hidden_heading = "<details><summary>More</summary><h2>Fields</h2></details><p>" + "word " * 1000 + "</p>"
    assert problems(make_doc(where=hidden_heading + WHERE))[0].startswith("it shows 1"), "a folded h2 exempts nothing"


TABLE = (
    "<table><tr><th></th><th>Before</th><th>After</th></tr><tr><td>Retries</td><td>none</td><td>three</td></tr></table>"
)
SVG = "<svg><text>Before</text><text>After</text></svg>"


def baseline(changes: str, base: str = "main") -> list[str]:
    page = make_top("<p>Fine.</p>", changes)
    return find_doc_problems(page, False, "Sam", None, LIMITS, base, CLEAN_ROUND)


def test_a_before_with_no_baseline_near_it_is_refused() -> None:
    assert baseline(f"<p>The retry loop.</p>{TABLE}<p>Three tries now.</p>") == [
        "a table under 'What changes and why' shows a Before without saying what it is; say it there or in the "
        "paragraph or caption next to it: 'main today', 'branch <name>' (the name in code), or "
        "'hypothetical'"
    ]
    assert len(baseline(f"<figure>{SVG}<figcaption>Retries.</figcaption></figure>")) == 1, "an svg label"
    mermaid = '<pre class="mermaid">flowchart LR\n  A["Before: one try"] --> B["After: three"]</pre>'
    assert len(baseline(mermaid)) == 1, "a Mermaid label"
    assert len(baseline('<img src="a.png" alt="Before: one try">')) == 1, "an image's alt text"
    assert len(baseline("<h3>Before and after</h3><p>One try, then three.</p>")) == 1, "a heading"
    assert len(baseline("<p><b>Before:</b> one try.</p>")) == 1, "a bold label"
    assert len(baseline("<ul><li>Before: one try.</li></ul>")) == 1, "a labelled line"
    assert len(baseline(f"<p>Today on main.</p><p>Gap.</p>{TABLE}")) == 1, "two blocks away is not near"
    assert len(baseline("<p>Before: it fails on main.py.</p>")) == 1, "a file named main is no baseline"
    assert len(baseline("<p>Retry count.<br>Before: one try.<br>After: three.</p>")) == 1, "a line after a break"
    assert len(baseline("<p>Before: this branch - it retries once.</p>")) == 1, "a dash is no branch name"
    assert len(baseline("<figure><h3>Before</h3><p>One try.</p></figure>")) == 1, "a heading inside a figure"
    assert len(baseline("<figure><p>Retries.</p><p>Before: one try.</p></figure>")) == 1, "a line inside a figure"
    wrapper = '<div class="mermaid-wrapper"><p>Main today.</p><p>Gap.</p><p>Before: one try.</p></div>'
    assert len(baseline(wrapper)) == 1, "only the class mermaid is a diagram"


def test_a_before_that_names_main_today_a_branch_or_a_hypothetical_passes() -> None:
    assert baseline(f"<p>Before is main today.</p>{TABLE}") == []
    assert baseline(TABLE.replace("<th>Before</th>", "<th>Before (on main)</th>")) == []
    assert baseline(f"{TABLE}<p>Before is branch <code>feature/retry</code>, not merged.</p>") == []
    assert baseline("<p>Before: branch feature.retry has one try.</p>") == []
    assert baseline(f"<figure>{SVG}<figcaption>Before: the <code>retry-v2</code> branch.</figcaption></figure>") == []
    assert baseline(f"{TABLE}<p>Before is hypothetical: the design we did not take.</p>") == []
    assert baseline(f"<p>Before is release-2 today.</p>{TABLE}", base="release-2") == []
    assert len(baseline(f"<p>Before is release-2 today.</p>{TABLE}")) == 1, "only the PR's base names today"
    assert baseline("<p>Before (main): one try.</p>") == []
    assert baseline("<p>Before: main\n today.</p>") == [], "as a browser shows the words"
    assert baseline("<table><tr><th>Before</th><td>main today</td></tr></table>") == []
    assert baseline(f"<figure>{SVG}<figcaption>main today</figcaption></figure>") == []
    assert baseline("<p>Before and after: it fails on <code>origin/main</code> and passes here.</p>") == []
    assert baseline("<p>Before: <code>31e1f06e8</code>. After: <code>16b443814</code>.</p>") == []
    assert baseline(TABLE.replace("<th>Before</th>", "<th>Before (#12 today)</th>")) == [], "the PR it builds on"
    assert baseline(f"<p>Before is PR #12 today.</p>{TABLE}") == []
    assert baseline(f"<p>Before is acme/web#12 today.</p>{TABLE}") == []
    assert baseline("<p>Before: see #12, one try.</p>") != [], "a PR number alone names no state"


@pytest.mark.parametrize("base", ["release-2", "origin/release-2"])
@pytest.mark.parametrize("label", ["release-2 today", "origin/release-2 today"])
def test_the_base_names_today_with_or_without_origin(base: str, label: str) -> None:
    assert baseline(f"<p>Before is {label}.</p>{TABLE}", base=base) == []


@pytest.mark.parametrize("base", ["release-2", "origin/release-2"])
def test_a_wrong_base_name_is_refused_with_or_without_origin(base: str) -> None:
    (problem,) = baseline(f"<p>Before is release-3 today.</p>{TABLE}", base=base)
    assert "'release-2 today'" in problem


def test_a_doc_without_a_before_passes() -> None:
    prose = (
        "<p>Before registering, run the tests.</p><p><b>Before you merge</b>, read it.</p>"
        "<p>Before/after timings of four shapes.</p><p>It lands <b>before this PR merges</b>.</p>"
    )
    assert baseline(prose + "<svg><text>retry before timeout</text></svg>") == []


def glossary(changes: str) -> list[str]:
    return [line for line in baseline(changes) if "term" in line]


def test_a_term_list_written_as_prose_is_refused() -> None:
    prose = "<p>Run: one pass of the scan. Window: the hour it covers. Cursor: where the last run stopped.</p>"
    assert glossary(prose) == [
        "a paragraph under 'What changes and why' (\"Run: one pass of the scan. …\") is a term list written as "
        "prose, with 3 'term: meaning' pairs; make it a list (<ul> or <dl>) or a two-column table"
    ]
    lines = "<p>Run \u2014 one pass.<br>Window \u2014 the hour.<br>Cursor = where it stopped</p>"
    assert len(glossary(lines)) == 1, "pairs on lines of their own"
    assert len(glossary("<p>Run:\none pass. Window:\nthe hour. Cursor:\nwhere it stopped.</p>")) == 1
    section = "<h3>Words used here</h3><p>Run: one pass.</p><p>Window: the hour.</p><p>Cursor: where it stopped.</p>"
    assert glossary(section) == [
        "'Words used here' defines 3 terms in paragraphs; make it a list (<ul> or <dl>) or a two-column table"
    ]


def test_two_term_pairs_in_a_paragraph_make_a_list_under_any_heading() -> None:
    one = "<h3>Words used in the tables</h3><p>Run: one pass of the scan. Window: the hour it covers.</p>"
    assert glossary(one) == [
        "a paragraph under 'What changes and why' (\"Run: one pass of the scan. …\") is a term list written as "
        "prose, with 2 'term: meaning' pairs; make it a list (<ul> or <dl>) or a two-column table"
    ]
    two = "<h3>Terms</h3><p>Run: one pass.</p><p>Window: the hour.</p>"
    assert glossary(two) == [
        "'Terms' defines 2 terms in paragraphs; make it a list (<ul> or <dl>) or a two-column table"
    ]
    assert glossary("<h3>Terms</h3><p>Run: one pass of the scan, each hour.</p>") == []
    (anywhere,) = glossary("<p>Run: one pass of the scan. Window: the hour it covers.</p>")
    assert "with 2 'term: meaning' pairs" in anywhere, "no glossary heading needed"
    assert glossary("<p>Run: one pass of the scan, each hour. It ends when the window closes.</p>") == []


def test_a_term_list_as_a_list_or_a_table_and_a_paragraph_with_one_colon_pass() -> None:
    terms = [("Run", "one pass."), ("Window", "the hour."), ("Cursor", "where it stopped.")]
    dl = "<h3>Terms</h3><dl>" + "".join(f"<dt>{term}</dt><dd>{meaning}</dd>" for term, meaning in terms) + "</dl>"
    ul = "<ul>" + "".join(f"<li>{term}: {meaning}</li>" for term, meaning in terms) + "</ul>"
    table = "<table>" + "".join(f"<tr><td>{term}</td><td>{meaning}</td></tr>" for term, meaning in terms) + "</table>"
    paragraphs = (
        "<h3>Terms</h3><ul>" + "".join(f"<li><p>{term}: {meaning}</p></li>" for term, meaning in terms) + "</ul>"
    )
    assert glossary(dl) == glossary(ul) == glossary(table) == glossary(paragraphs) == []
    assert glossary("<p>The scan has one job: it reads each run. It stops at 12:30. It writes the cursor.</p>") == []
    risk = "<p>Scenario: a scan fails. Who: no one yet. Handling: accepted; the next run retries.</p>"
    assert glossary(risk) == [], "a risk's parts, as Costs and risks asks for them"


def run_standalone(tmp_path: Path, page: bytes, *args: str) -> subprocess.CompletedProcess[str]:
    """As a host without guild runs it: the lone file copied elsewhere, no site-packages, no bridge package."""
    checker = tmp_path / "skill" / "review_doc_check.py"
    checker.parent.mkdir(exist_ok=True)
    shutil.copy(Path(review_doc_check.__file__), checker)
    doc = tmp_path / "doc.html"
    doc.write_bytes(page)
    if "--no-rounds" in args:
        args = tuple(arg for arg in args if arg != "--no-rounds")
    else:
        record_reader_round(str(doc), 1, [], "right", 0)
    return subprocess.run(
        [sys.executable, "-I", "-S", str(checker), str(doc), *args],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip


def test_a_doc_with_a_data_image_fails_where_the_ui_check_cannot_run_and_one_with_a_file_image_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_worktree(tmp_path)
    git("checkout", "-q", "main", cwd=repo)
    embedded = make_doc(last='<img src="data:image/png;base64,iVBORw0KGgo=">')
    beside = make_doc(last='<img src="shot.png">')

    failed = run_standalone(tmp_path, embedded, "--repo", str(repo))
    passed = run_standalone(tmp_path, beside, "--repo", str(repo))

    assert failed.returncode == 1, failed.stderr
    assert "embeds an image as a data: URL" in failed.stdout and "beside the doc" in failed.stdout
    assert passed.returncode == 0, passed.stdout


def test_the_checks_run_as_a_lone_script_find_what_registration_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_worktree(tmp_path)
    git("checkout", "-q", "main", cwd=repo)
    bare = make_doc(WHERE.replace("src/app/run.py", "run.py"), first="Summary")

    done = run_standalone(tmp_path, bare, "--repo", str(repo))

    assert done.returncode == 1, done.stderr
    expected = find_doc_problems(bare, False, "the owner", FILES, review_doc_check.DEFAULT_LIMITS, "main", CLEAN_ROUND)
    assert len(expected) == 2
    assert done.stdout.splitlines() == [f"- {problem}" for problem in expected]
    done = run_standalone(tmp_path, make_doc(), "--repo", str(repo))
    assert (done.returncode, done.stdout.strip()) == (
        0,
        "passes the checks it ran; not run: the screenshot and sandbox checks of a UI change and the naming check "
        "line (no guild config file here); other PR numbers (pass --pr)",
    ), "a pass names each check it could not run"
    config = tmp_path / "config.toml"
    config.write_text("")
    monkeypatch.setenv("BRIDGE_CONFIG", str(config))
    done = run_standalone(tmp_path, make_doc(), "--repo", str(repo), "--pr", "7")
    assert (done.returncode, done.stdout.strip()) == (0, "passes the checks guild review doc runs")


def test_the_lone_script_without_tomllib_or_with_a_bad_ui_setting_names_the_ui_checks_as_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = make_worktree(tmp_path)
    git("checkout", "-q", "main", cwd=repo)
    config = tmp_path / "config.toml"
    config.write_text('review_ui_paths = ["src/app/*"]\n')
    monkeypatch.setenv("BRIDGE_CONFIG", str(config))
    run_standalone(tmp_path, make_doc(), "--repo", str(repo), "--pr", "7")
    checker = tmp_path / "skill" / "review_doc_check.py"
    no_tomllib = (
        f"import sys; sys.modules['tomllib'] = None; sys.argv = [{str(checker)!r}, 'doc.html', '--repo', "
        f"{str(repo)!r}, '--pr', '7']; exec(compile(open(sys.argv[0]).read(), sys.argv[0], 'exec'))"
    )

    done = subprocess.run(
        [sys.executable, "-I", "-S", "-c", no_tomllib], cwd=tmp_path, capture_output=True, text=True, timeout=60
    )

    assert (done.returncode, done.stdout.strip()) == (
        0,
        "passes the checks it ran; not run: the screenshot and sandbox checks of a UI change and the naming check "
        "line (reading guild's config needs Python 3.11 or newer)",
    ), "a python3 older than 3.11 still runs every other check"
    for bad in ('review_ui_paths = "src/app/run.py"', 'review_generated_files = [""]', "review_ui_paths = ["):
        config.write_text(bad + "\n")
        done = run_standalone(tmp_path, make_doc(), "--repo", str(repo), "--pr", "7")
        assert done.returncode == 0, bad
        assert done.stdout.startswith("passes the checks it ran; not run: the screenshot and sandbox checks"), bad


def test_the_lone_script_refuses_a_ui_change_without_a_screenshot_as_registration_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, second = make_worktree(tmp_path)
    git("checkout", "-q", "main", cwd=repo)
    (repo / "src" / "app" / "run.py").write_text("x = 3\n")
    git("commit", "-qam", "three", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    config = tmp_path / "config.toml"
    config.write_text('review_ui_paths = ["src/app/*"]\n')
    monkeypatch.setenv("BRIDGE_CONFIG", str(config))
    page = make_doc().replace(b"<html>", f'<html><meta name="pr-head" content="{head}">'.encode())
    args = ("--repo", str(repo), "--base", second, "--pr", "7")

    done = run_standalone(tmp_path, page, *args)

    assert done.returncode == 1
    assert "changes UI code (src/app/run.py) but the doc has no screenshot" in done.stdout
    (tmp_path / "shot.png").write_bytes(b"\x89PNG-bytes")
    done = run_standalone(tmp_path, page.replace(b"</body>", SHOT.encode() + b"</body>"), *args)
    assert (done.returncode, done.stdout.strip()) == (0, "passes the checks guild review doc runs")


def test_the_lone_script_looks_paths_up_at_the_commit_the_doc_names(tmp_path: Path) -> None:
    repo, second = make_worktree(tmp_path)
    page = make_doc()

    assert run_standalone(tmp_path, page, "--repo", str(repo)).returncode == 1, "tests/test_run.py is not at HEAD"
    named = page.replace(b"<html>", f'<html><meta name="pr-head" content="{second}">'.encode())
    assert run_standalone(tmp_path, named, "--repo", str(repo)).returncode == 0


def test_the_lone_script_without_a_checkout_skips_paths_and_says_so(tmp_path: Path) -> None:
    done = run_standalone(tmp_path, make_doc(WHERE.replace("src/app/run.py", "run.py")), "--repo", str(tmp_path))

    assert done.returncode == 0
    assert "has no commit HEAD, so Where to look paths were not looked up" in done.stderr


def test_the_lone_scripts_limits_are_configs_defaults() -> None:
    assert LIMITS == review_doc_check.DEFAULT_LIMITS


def decided(summary: str, body: str = "", mark: str = "decided") -> bytes:
    head = f"<summary><b>{summary}</b> <span class='mark {mark}'>{mark}</span></summary>"
    block = f"<details class='item'>{head}{body}</details>"
    return make_doc(last=block)


def test_a_decided_block_carries_the_owners_words_or_the_number_of_his_answer() -> None:
    (refused,) = problems(decided("Only admins manage keys", "<p>Alternatives: any member.</p>"))
    assert refused.startswith("the decided block 'Only admins manage keys' has no Q#N and no quoted words of Sam")
    assert problems(decided("Only admins manage keys", "<p>Answer Q#882.</p>")) == []
    assert problems(decided("Only admins manage keys", "<blockquote>admins only</blockquote>")) == []
    assert problems(decided("Only admins manage keys", "<p>Sam: \u201cadmins only\u201d.</p>")) == []


def test_a_technical_decision_made_by_the_author_needs_no_words_of_the_owner() -> None:
    assert problems(decided("Retry uses a jittered backoff", mark="technical")) == []
    both = make_doc(
        last="<details class='item'><summary>Index added <span class='mark decided'>decided</span> "
        "<span class='mark technical'>technical</span></summary></details>"
    )
    assert problems(both) == []


def test_a_product_decisions_line_without_the_owners_words_is_refused_unless_it_says_none() -> None:
    def line(text: str) -> list[str]:
        return problems(make_doc(last=f"<p>{text}</p>"))

    (refused,) = line("Product decisions: only admins manage keys.")
    assert "Product decisions line 'only admins manage keys.' has no Q#N" in refused
    assert line("Product decisions: only admins manage keys (Q#882).") == []
    assert line("Product decisions: none.") == []


def test_passed_in_the_checks_line_needs_a_last_round_explained_right_with_every_flagged_term_wrapped_or_gone() -> None:
    def refused(rounds: list[tuple[int, list[str], str, int | None]], body: str = "") -> list[str]:
        return find_doc_problems(make_doc(last=body), False, "Sam", None, LIMITS, "main", rounds)

    wrapped = '<p>a <ins title="one that holds one">Singleton</ins> here</p>'
    assert refused([(3, [], "right", 1)]) == []
    assert refused([(1, ["term"], "wrong", 1), (2, [], "right", 1)]) == []
    assert refused([(7, ["Singleton"], "right", 1)], wrapped) == []
    assert refused([(7, ["Singleton"], "right", 1)]) == []
    (none,) = refused([])
    assert "says the first reader passed, but no round is recorded" in none
    (bare,) = refused([(3, ["Singleton", "fold"], "right", 1)], "<p>a Singleton and a <ins title='x'>fold</ins></p>")
    assert "round 3 flagged terms the doc still uses bare (Singleton)" in bare
    (wrong,) = refused([(1, [], "right", 1), (4, [], "wrong", 1)])
    assert "round 4 is not recorded as explained right" in wrong
    (unrecorded,) = refused([(2, [], "", 1)])
    assert "round 2 is not recorded as explained right" in unrecorded


def record_round(
    tmp_path: Path, page: bytes, number: int, explained: str, substance: int, *terms: str
) -> subprocess.CompletedProcess[str]:
    args = [arg for term in terms for arg in ("--term", term)]
    return run_standalone(
        tmp_path, page, "--no-rounds", "--reader-round", str(number), "--explained", explained,
        "--substance", str(substance), *args,
    )  # fmt: skip


def test_a_wrong_round_past_three_that_found_no_substance_needs_a_recorded_allowance_with_its_reason(
    tmp_path: Path,
) -> None:
    page = make_doc()
    for number in (1, 2, 3):
        assert record_round(tmp_path, page, number, "wrong", 0).returncode == 0
    refused = record_round(tmp_path, page, 4, "wrong", 0)
    assert refused.returncode == 1
    assert "round 4 is over the 3 readers a doc gets, explained wrong and found no substance" in refused.stderr
    no_reason = run_standalone(tmp_path, page, "--no-rounds", "--allow-rounds", "5")
    assert no_reason.returncode == 2 and "--allow-rounds needs --reason" in no_reason.stderr
    allowed = run_standalone(tmp_path, page, "--no-rounds", "--allow-rounds", "5", "--reason", "new top section")
    assert allowed.stdout.strip() == "allowed reader rounds up to 5"
    assert record_round(tmp_path, page, 4, "wrong", 0).returncode == 0
    assert record_round(tmp_path, page, 6, "wrong", 0).returncode == 1
    lines = (tmp_path / "doc.html.reader-rounds").read_text().splitlines()
    assert any('"reason": "new top section"' in line for line in lines)
    assert read_reader_rounds(str(tmp_path / "doc.html"))[-1] == (4, [], "wrong", 0)


def test_a_round_past_three_that_finds_substance_needs_no_allowance(tmp_path: Path) -> None:
    page = make_doc()
    for number in (1, 2, 3, 4, 5):
        assert record_round(tmp_path, page, number, "wrong", 2).returncode == 0
    assert record_round(tmp_path, page, 6, "right", 1).returncode == 0


def test_a_round_needs_its_substance_count(tmp_path: Path) -> None:
    missing = run_standalone(tmp_path, make_doc(), "--no-rounds", "--reader-round", "1", "--explained", "right")
    assert missing.returncode == 2 and "--reader-round needs --substance N" in missing.stderr
    negative = run_standalone(
        tmp_path, make_doc(), "--no-rounds", "--reader-round", "1", "--explained", "right", "--substance", "-1"
    )
    assert negative.returncode == 2 and "--reader-round needs --substance N" in negative.stderr


def test_two_rounds_in_a_row_without_substance_end_the_rounds_with_open_terms_listed_not_wrapped(
    tmp_path: Path,
) -> None:
    page = make_doc()
    assert record_round(tmp_path, page, 1, "wrong", 3).stdout.strip() == (
        "recorded round 1: 0 flagged terms, 3 substance"
    )
    assert "recorded round 2" in record_round(tmp_path, page, 2, "right", 0).stdout
    stop = record_round(tmp_path, page, 3, "right", 0, "fold")
    assert stop.returncode == 0 and stop.stdout.strip() == (
        "no more reader rounds: rounds 2 and 3 explained right and found no substance; list any terms still open "
        "under an 'Open reader notes' part at the top and register"
    )
    again = record_round(tmp_path, page, 4, "wrong", 0)
    assert again.returncode == 0 and again.stdout.startswith("round 4 not recorded: no more reader rounds: rounds 2")
    rounds = read_reader_rounds(str(tmp_path / "doc.html"))
    assert rounds[-1] == (3, ["fold"], "right", 0)
    bare_term = make_doc(last="<p>a fold here</p>")
    assert find_doc_problems(bare_term, False, "Sam", None, LIMITS, "main", rounds) == []
    unsaid = make_doc().replace(PASSED.encode(), b"")
    (stop_hint,) = [p for p in find_doc_problems(unsaid, False, "Sam", None, LIMITS, "main", rounds) if "reader" in p]
    assert "does not say the first reader passed in round 3: no more reader rounds" in stop_hint


def test_a_round_with_substance_resets_the_count_toward_the_end(tmp_path: Path) -> None:
    page = make_doc()
    record_round(tmp_path, page, 1, "right", 0)
    assert "recorded round 2" in record_round(tmp_path, page, 2, "right", 1).stdout
    assert "recorded round 3" in record_round(tmp_path, page, 3, "right", 0).stdout
    assert record_round(tmp_path, page, 4, "right", 0).stdout.startswith("no more reader rounds: rounds 3 and 4")


def test_a_wrong_explain_back_never_ends_the_rounds_and_is_refused_as_a_pass(tmp_path: Path) -> None:
    page = make_doc()
    record_round(tmp_path, page, 1, "right", 0)
    assert "recorded round 2" in record_round(tmp_path, page, 2, "wrong", 0).stdout
    assert "recorded round 3" in record_round(tmp_path, page, 3, "right", 0).stdout
    assert record_round(tmp_path, page, 4, "right", 0).stdout.startswith("no more reader rounds: rounds 3 and 4")
    rounds = read_reader_rounds(str(tmp_path / "doc.html"))[:2]
    (wrong,) = [p for p in find_doc_problems(page, False, "Sam", None, LIMITS, "main", rounds) if "reader" in p]
    assert "round 2 is not recorded as explained right" in wrong


def test_rounds_recorded_before_the_substance_count_never_end_the_rounds_by_themselves(tmp_path: Path) -> None:
    doc = tmp_path / "doc.html"
    old_lines = [json.dumps({"round": n, "terms": [], "explained": "right"}) for n in (4, 5)]
    (tmp_path / "doc.html.reader-rounds").write_text("\n".join(old_lines) + "\n")
    assert read_reader_rounds(str(doc))[-1] == (5, [], "right", None)
    assert "recorded round 6" in record_round(tmp_path, make_doc(), 6, "right", 0).stdout
    assert record_round(tmp_path, make_doc(), 7, "right", 0).stdout.startswith("no more reader rounds: rounds 6 and 7")


def test_registration_reads_the_rounds_beside_the_source_doc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bridge.review_worktree.read_reader_rounds", read_reader_rounds)
    conn = setup_pr(tmp_path)
    source = tmp_path / "doc.html"
    source.write_bytes(make_doc())
    with pytest.raises(DocError, match="no round is recorded"), transaction(conn):
        register_doc(conn, REVIEWS_CONFIG, REF, source, NOW)
    record_reader_round(str(source), 1, [], "right", 0)
    with transaction(conn):
        register_doc(conn, REVIEWS_CONFIG, REF, source, NOW)


UI = ("web/**", "admin/src/**")
SHOT = '<p><img src="shot.png" alt="the new button"></p>'


def test_a_pr_that_changes_ui_code_needs_a_raster_screenshot_that_exists_beside_the_doc() -> None:
    page = make_doc().decode()
    find = review_doc_check.find_screenshot_problems
    (refused,) = find(page, ["web/app/Button.tsx", "web/a.css"], UI, [])
    assert refused.startswith("the PR changes UI code (web/app/Button.tsx and 1 more) but the doc has no screenshot")
    assert "Playwright in a hidden window" in refused and "an svg, a data: image or a missing file" in refused
    assert find(page.replace("</body>", f"{SHOT}</body>"), ["web/app/Button.tsx"], UI, ["shot.png"]) == []


def test_a_screenshot_inside_a_closed_fold_does_not_count_but_one_outside_or_in_an_open_fold_does() -> None:
    page = make_doc().decode()
    find = review_doc_check.find_screenshot_problems
    web = ["web/app/Button.tsx"]
    folded = page.replace("</body>", f"<details><summary>Screens</summary>{SHOT}</details></body>")
    (refused,) = find(folded, web, UI, ["shot.png"])
    assert "screenshots are all inside a closed <details>" in refused
    nested = page.replace("</body>", f"<details open><details><summary>s</summary>{SHOT}</details></details></body>")
    assert len(find(nested, web, UI, ["shot.png"])) == 1
    both = folded.replace("</body>", '<img src="other.png"></body>')
    assert find(both, web, UI, ["shot.png", "other.png"]) == []
    opened = page.replace("</body>", f"<details open><summary>Screens</summary>{SHOT}</details></body>")
    assert find(opened, web, UI, ["shot.png"]) == []


def test_changes_outside_the_ui_paths_and_tests_need_no_screenshot() -> None:
    page = make_doc().decode()
    fixtures_and_types = ["web/components/exports/__fixtures__/jobs.ts", "web/src/types/export.ts", "web/a.d.ts"]
    for changed in (
        ["src/app/run.py"],
        ["web/Button.test.tsx", "web/__tests__/a.tsx", "web/tests/b.ts"],
        fixtures_and_types,
    ):
        assert review_doc_check.find_screenshot_problems(page, changed, UI, []) == [], changed
    assert review_doc_check.find_screenshot_problems(page, ["web/Button.tsx"], (), []) == []
    assert review_doc_check.find_screenshot_problems(page, None, (), []) == []


def test_changed_files_that_cannot_be_read_refuse_the_doc_when_ui_paths_are_set() -> None:
    page = make_doc().decode()
    unreadable: list[list[str] | None] = [None, []]
    for changed in unreadable:
        (refused,) = review_doc_check.find_screenshot_problems(page, changed, UI, ["shot.png"])
        assert "changed files cannot be read" in refused and "once the PR has its review worktree" in refused


SANDBOX = "https://pr-12.sandbox.example.com/"


def find_sandbox(page: str, counts: dict[str, int] | None) -> list[str]:
    return review_doc_check.find_sandbox_problems(page, counts, UI, ("*.lock",))


def with_body(extra: str) -> str:
    return make_doc().decode().replace("</body>", f"{extra}</body>")


BIG = {"web/app/Button.tsx": 120}


def test_a_pr_with_100_ui_lines_needs_a_sandbox_link_in_the_doc() -> None:
    counts = {"web/app/Button.tsx": 70, "admin/src/Form.tsx": 50}
    (refused,) = find_sandbox(make_doc().decode(), counts)
    assert "changes 120 UI lines" in refused and "no sandbox link" in refused
    assert find_sandbox(with_body(f'<p>Try it: <a href="{SANDBOX}">sandbox</a></p>'), counts) == []
    assert find_sandbox(with_body(f"<p>{SANDBOX}</p>"), counts) == []


def test_a_sandbox_link_inside_a_closed_fold_does_not_count() -> None:
    folded = with_body(f"<details><summary>Links</summary><p>{SANDBOX}</p></details>")
    (refused,) = find_sandbox(folded, BIG)
    assert "no sandbox link" in refused


def test_only_a_rendered_whole_url_on_a_sandbox_host_label_counts() -> None:
    urls = review_doc_check.find_sandbox_urls
    page = with_body(
        f'<script>var u = "{SANDBOX}"</script><style>/* {SANDBOX} */</style>'
        f'<template><a href="{SANDBOX}">x</a></template>'
        '<a href="https://not-sandbox.example.com/">a</a><a href="https://pr-1.sandbox.example.com@elsewhere.test/">b</a>'
        '<a href="ftp://pr-1.sandbox.example.com/">c</a>'
    )
    assert urls(page) == []
    hidden = with_body(
        f'<p hidden><span><a href="{SANDBOX}">x</a></span> {SANDBOX}</p><div hidden><div></div>{SANDBOX}</div>'
    )
    assert urls(hidden) == []
    assert urls(with_body(f'<p hidden>x</p><a href="{SANDBOX}">y</a>')) == [SANDBOX]
    assert urls(with_body('<a href="https://pr-1.sandbox.example.com/a.">a</a>')) == [
        "https://pr-1.sandbox.example.com/a."
    ]
    kept = with_body(
        '<a href="https://pr-1.sandbox.example.com/app?tab=2#x">a</a> and https://pr-2.sandbox.example.com.'
    )
    assert urls(kept) == ["https://pr-1.sandbox.example.com/app?tab=2#x", "https://pr-2.sandbox.example.com"]


def test_tests_stories_snapshots_and_under_100_ui_lines_need_no_sandbox() -> None:
    page = make_doc().decode()
    noise = {"web/A.test.tsx": 60, "web/A.stories.tsx": 40, "web/__snapshots__/A.snap": 90, "web/pnpm.lock": 90}
    assert find_sandbox(page, noise) == []
    assert find_sandbox(page, {"web/app/Button.tsx": 99, "src/server.py": 500}) == []
    assert find_sandbox(page, {"web/app/Button.tsx": 99, "web/b.snap": 99}) == []


def test_line_counts_that_cannot_be_read_refuse_the_doc_when_ui_paths_are_set() -> None:
    (refused,) = find_sandbox(make_doc().decode(), None)
    assert "line counts cannot be read" in refused
    assert review_doc_check.find_sandbox_problems(make_doc().decode(), None, (), ()) == []


def test_the_lines_a_pr_changes_come_from_numstat_in_the_review_worktree(tmp_path: Path) -> None:
    repo, second = make_worktree(tmp_path)
    first = git("rev-parse", "HEAD", cwd=repo)
    counts = count_changed_lines(repo, first, second)
    assert counts is not None and set(counts) == {"tests/test_run.py"} and counts["tests/test_run.py"] > 0
    assert count_changed_lines(repo, "no-such-base", second) is None
    assert count_changed_lines(tmp_path / "missing", first, second) is None


def test_a_renamed_file_is_counted_once_under_its_new_name(tmp_path: Path) -> None:
    repo, first = make_worktree(tmp_path)
    git("mv", "src/app/run.py", "src/app/runner.py", cwd=repo)
    (repo / "src" / "app" / "runner.py").write_text("x = 1\ny = 2\n")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "rename", cwd=repo)
    assert count_changed_lines(repo, first, "HEAD") == {"src/app/runner.py": 1}


def test_a_non_ascii_path_is_counted_under_its_real_name(tmp_path: Path) -> None:
    repo, first = make_worktree(tmp_path)
    (repo / "web").mkdir()
    (repo / "web" / "écran.tsx").write_text("a\nb\n")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "ui", cwd=repo)
    assert count_changed_lines(repo, first, "HEAD") == {"web/écran.tsx": 2}


def test_the_files_a_pr_changes_come_from_the_review_worktree(tmp_path: Path) -> None:
    repo, second = make_worktree(tmp_path)
    first = git("rev-parse", "HEAD", cwd=repo)
    assert list_changed_files(repo, first, second) == ["tests/test_run.py"]
    assert list_changed_files(repo, "no-such-base", second) is None
    assert list_changed_files(tmp_path / "missing", first, second) is None


def test_registration_refuses_a_doc_without_a_screenshot_when_the_pr_changes_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    worktree, _ = make_worktree(tmp_path)
    git("checkout", "-q", "main", cwd=worktree)
    base = git("rev-parse", "HEAD~1", cwd=worktree)
    (worktree / "src" / "app" / "run.py").write_text("x = 3\n")
    git("commit", "-qam", "three", cwd=worktree)
    head = git("rev-parse", "HEAD", cwd=worktree)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET wt_path = ?, base = ?, head_oid = ?", (str(worktree), base, head))
    config = dataclasses.replace(REVIEWS_CONFIG, review_ui_paths=("src/app/*",))
    source = tmp_path / "doc.html"
    source.write_bytes(make_doc())
    with pytest.raises(DocError, match=r"changes UI code \(src/app/run.py\)"), transaction(conn):
        register_doc(conn, config, REF, source, NOW)
    for bad in ("shot.svg", "shot.gif", "missing.png"):
        source.write_bytes(make_doc().replace(b"</body>", SHOT.replace("shot.png", bad).encode() + b"</body>"))
        (tmp_path / "shot.svg").write_text("<svg/>")
        (tmp_path / "shot.gif").write_bytes(b"GIF89a")
        with pytest.raises(DocError, match="has no screenshot"), transaction(conn):
            register_doc(conn, config, REF, source, NOW)
    source.write_bytes(make_doc().replace(b"</body>", SHOT.encode() + b"</body>"))
    (tmp_path / "shot.png").write_bytes(b"\x89PNG-bytes")
    with transaction(conn):
        register_doc(conn, config, REF, source, NOW)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET wt_path = ''")
    with pytest.raises(DocError, match="changed files cannot be read"), transaction(conn):
        register_doc(conn, config, REF, source, NOW)


def test_a_pr_with_no_review_worktree_is_checked_from_the_paths_the_queue_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    config = dataclasses.replace(REVIEWS_CONFIG, review_ui_paths=("src/app/*",))
    source = tmp_path / "doc.html"
    source.write_bytes(make_doc())

    def register_with_files(files: str) -> None:
        with transaction(conn):
            conn.execute("UPDATE review_prs SET wt_path = '', files = ?", (files,))
            register_doc(conn, config, REF, source, NOW)

    register_with_files('[".github/workflows/ci.yml", "tests/test_run.py"]')
    with pytest.raises(DocError, match="has no screenshot"):
        register_with_files('["src/app/run.py"]')
    source.write_bytes(make_doc().replace(b"</body>", SHOT.encode() + b"</body>"))
    (tmp_path / "shot.png").write_bytes(b"\x89PNG-bytes")
    with pytest.raises(DocError, match="line counts cannot be read"):
        register_with_files('["src/app/run.py"]')


def test_svg_text_under_14px_is_flagged_by_the_rule_or_element_that_sets_it_and_14px_passes() -> None:
    style = "<style>svg text{font:12px sans-serif} .text{font-size:9px} p{font-size:12px}</style>"
    diagram = "<svg><text x='1'>a</text></svg>"
    (rule,) = review_doc_check.find_small_svg_text_problems(f"{style}{diagram}")
    assert "the rule 'svg text' sets 12px" in rule and "14px or more" in rule
    (attribute,) = review_doc_check.find_small_svg_text_problems("<svg><text font-size='11'>a</text></svg>")
    assert "<text> with font-size 11px" in attribute
    (inline,) = review_doc_check.find_small_svg_text_problems("<svg><tspan style='font-size: 10px'>a</tspan></svg>")
    assert "<tspan> with font-size 10px" in inline
    assert review_doc_check.find_small_svg_text_problems(style.replace("12px sans", "14px sans") + diagram) == []
    assert (
        review_doc_check.find_small_svg_text_problems("<p style='font-size:12px'>x</p><text font-size='9'>t</text>")
        == []
    )


def test_a_reader_that_explains_right_passes_and_from_round_three_its_findings_are_listed_not_rewritten() -> None:
    verified = "first reader: 5 rounds, explains right; later findings listed"
    text = "<p>The scheduler retries a job.</p>"
    assert review_doc_check.find_first_reader_problems(verified, [(5, ["scheduler"], "right", 1)], text) == []
    (refused,) = review_doc_check.find_first_reader_problems(verified, [(2, ["scheduler"], "right", 1)], text)
    assert "flagged terms the doc still uses bare (scheduler)" in refused
    assert review_doc_check.find_first_reader_problems("first reader: not explained right", [], text)


def test_a_fixed_in_claim_whose_changes_are_gone_at_the_head_is_found(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    git("config", "user.email", "t@e", cwd=repo)
    git("config", "user.name", "t", cwd=repo)
    (repo / "a.py").write_text("keep = 1\nfix = 2\n")
    (repo / "b.py").write_text("other = 1\n")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "base", cwd=repo)
    (repo / "a.py").write_text("keep = 1\nfix = 2\nfixed = True\n")
    (repo / "b.py").write_text("other = 1\nmore = 2\n")
    git("commit", "-qam", "fix", cwd=repo)
    fix = git("rev-parse", "--short", "HEAD", cwd=repo)
    (repo / "a.py").write_text("keep = 1\nfix = 2\n")
    git("commit", "-qam", "merge replaced it", cwd=repo)
    (repo / "c.py").write_text("")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "empty file", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    find = review_doc_check.find_lost_fixes

    def page(claim: str) -> str:
        return f"<p>{claim}</p>"

    assert find(page("Fixed in " + fix), str(repo), head) == [
        f"'fixed in {fix}' is not at the head: its changes to a.py are gone"
    ]
    assert find(page(f"fix: {fix}"), str(repo), head) == find(page(f"fixed by {fix}"), str(repo), head) != []
    folded = f"<details><summary>fixed in {fix}</summary><p>fixed by {fix}</p></details>"
    assert len(find(folded, str(repo), head)) == 1, "the Reviews part keeps its outcomes in a fold"
    assert find(f"<script>fixed in {fix}</script>", str(repo), head) == []
    assert find(f"<p>It is not fixed in {fix}. Once fixed by {fix}, it ships.</p>", str(repo), head) == []
    assert find(f"<p>Fixed in {fix} if we cherry-pick it.</p>", str(repo), head) == []
    assert len(find(f"<ul><li>Logging: not a bug</li><li>Race: fixed in {fix}</li></ul>", str(repo), head)) == 1
    git("config", "color.ui", "always", cwd=repo)
    git("config", "diff.noprefix", "true", cwd=repo)
    assert len(find(page(f"fixed in {fix}"), str(repo), head)) == 1, "the user's git display settings do not matter"
    assert find(page(f"fixed in {fix}"), str(repo), fix) == [], "at the fix commit itself the lines are there"
    assert find(page("fixed in " + "0" * 12), str(repo), head) == [], "a sha the repo lacks is skipped"
    assert find(page(f"fixed in {fix}"), str(repo), "0" * 40) == [], "a head the repo lacks fails open"
    assert find(page(f"fixed in {fix}"), str(tmp_path / "none"), head) == []
    deleting = git("rev-parse", "--short", "HEAD~1", cwd=repo)
    assert find(page(f"fixed in {deleting}"), str(repo), head) == [], "a commit with only deletions is skipped"


def test_registered_doc_warns_about_a_fixed_in_claim_that_is_not_at_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    worktree, second = make_worktree(tmp_path)
    git("checkout", "-q", second, cwd=worktree)
    (worktree / "tests" / "test_run.py").write_text("x = 3\n")
    git("commit", "-qam", "three", cwd=worktree)
    head = git("rev-parse", "HEAD", cwd=worktree)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET wt_path = ?", (str(worktree),))
    marker = f'<html><head><meta name="pr-head" content="{head}"></head>'.encode()
    claim = f"<p>The race is fixed in {second[:10]}.</p>".encode()
    page = make_doc().replace(b"<html>", marker + claim)
    register(conn, tmp_path, page)
    assert warn_lost_fixes(conn, REF, page) == [
        f"'fixed in {second[:10]}' is not at the head: its changes to tests/test_run.py are gone"
    ]
    git("rm", "-q", "tests/test_run.py", cwd=worktree)
    git("commit", "-qm", "moved", cwd=worktree)
    moved = marker.replace(head.encode(), git("rev-parse", "HEAD", cwd=worktree).encode())
    assert warn_lost_fixes(conn, REF, make_doc().replace(b"<html>", moved + claim)) == [], (
        "a missing file may have moved"
    )


def test_a_failed_git_read_is_no_warning_and_a_path_with_spaces_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    git("config", "user.email", "t@e", cwd=repo)
    git("config", "user.name", "t", cwd=repo)
    (repo / "read me.txt").write_text("base\n")
    (repo / 'say "hi".txt').write_text("base\n")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "base", cwd=repo)
    (repo / "read me.txt").write_text("base\nfixed\n")
    (repo / 'say "hi".txt').write_text("base\nfixed\n")
    git("commit", "-qam", "fix", cwd=repo)
    fix = git("rev-parse", "--short", "HEAD", cwd=repo)
    page = f"<p>fixed in {fix}</p>"
    find = review_doc_check.find_lost_fixes
    assert find(page, str(repo), "HEAD") == [], "spaces and quotes in the path are read as the file's name"
    (repo / "read me.txt").write_text("base\n")
    git("commit", "-qam", "revert", cwd=repo)
    assert find(page, str(repo), "HEAD") == [
        f"'fixed in {fix}' is not at the head: its changes to read me.txt are gone"
    ]
    real_run = subprocess.run

    def timing_out(command: list[str], *args: object, **kwargs: object) -> object:
        if "cat-file" in command:
            raise subprocess.TimeoutExpired(command, 60)
        return real_run(command, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(review_doc_check.subprocess, "run", timing_out)
    assert find(page, str(repo), "HEAD") == []


def test_an_abbr_title_defines_a_term_like_an_ins_title() -> None:
    def refused(body: str) -> list[str]:
        return find_doc_problems(
            make_doc(last=body), False, "Sam", None, LIMITS, "main", [(3, ["Brightcast"], "right", 1)]
        )

    assert refused('<p>a <abbr title="a sync tool">Brightcast</abbr> run</p>') == []
    assert refused('<p>a <ins title="a sync tool">Brightcast</ins> run</p>') == []
    (bare,) = refused("<p>a Brightcast run</p>")
    assert "wrap each as <abbr title=...>term</abbr>" in bare


ORIGIN_LEAD = "<p><b>Where this came from:</b> The 3 March sync failed for two tenants. The next sync is Friday.</p>"


def test_where_the_install_asks_a_doc_without_a_where_this_came_from_part_is_refused() -> None:
    def origin(page: bytes) -> list[str]:
        return find_doc_problems(page, False, "Sam", None, LIMITS, "main", CLEAN_ROUND, origin_check=True)

    assert problems(make_top("<p>x.</p>")) == [], "off by default"
    (refused,) = origin(make_top("<p>x.</p>"))
    assert refused.startswith("it has no 'Where this came from' part")
    with_lead = make_top("<p>x.</p>").replace(b"<h2>In short</h2>", ORIGIN_LEAD.encode() + b"<h2>In short</h2>", 1)
    assert origin(with_lead) == []
    assert map_toml_to_config({"doc_origin_check": True}).doc_origin_check


def test_the_reference_markup_in_the_skill_passes_the_checker_with_the_origin_check_on() -> None:
    spec = (Path(review_doc_check.__file__).parents[2] / "agent/skills/bridge/review-doc.md").read_text()
    example = spec[spec.index("<p><b>Where this came from:</b>") :]
    example = example[: example.index("</p>") + 4].replace("\n", " ")
    page = make_top("<p>x.</p>").replace(
        b"<h2>In short</h2>", " ".join(example.split()).encode() + b"<h2>In short</h2>", 1
    )
    assert find_doc_problems(page, False, "Sam", None, LIMITS, "main", CLEAN_ROUND, origin_check=True) == []
    assert 'abbr title="' in example and example.count("<abbr") == 2
