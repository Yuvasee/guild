import dataclasses
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from test_review_worktree import NOW, REVIEWS_CONFIG
from test_reviews import REF, setup_pr

from bridge import review_doc_check
from bridge.config import map_toml_to_config
from bridge.db import transaction
from bridge.review_doc_check import count_changed_lines, find_doc_problems, list_changed_files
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


FIRST_SCREEN = (
    "<p><b>For:</b> Support leads, when they review a refund request.</p>"
    "<p><b>Problem today:</b> They cannot see why an order was refunded."
    ' <span class="mark from-code">from code</span></p>'
    "<p><b>After:</b> The refund page shows a reason next to each order.</p>"
    "<table><tr><th>Order</th><th>Reason</th></tr><tr><td>1001</td><td>arrived damaged</td></tr></table>"
    "<p><b>You decide:</b> Check that only support leads see the reason.</p>"
    "<p><b>Size and risk:</b> Lines changed: 940 production \u00b7 1,430 tests. The refund API stays as it is.</p>"
    "<p><b>Best place, ignoring ownership:</b> here. Refund reasons already live in this service.</p>"
)
NO_AFTER = FIRST_SCREEN.replace("<b>After:</b>", "<b>Then:</b>")
OLD_STRIP = '<dl class="verdict"><dt>Type</dt><dd>New feature</dd></dl>'
CLOSE = "<h2>What else could break</h2><p>Nothing else reads the reason.</p>"
CHECKS = (
    "<h2>Checks</h2><ul><li>The retry tests pass in CI.</li><li>Codex and Claude reviews: 0 open.</li>"
    "<li>Not run live: the export job.</li></ul>"
)


def make_doc(where: str = WHERE, first_screen: str = FIRST_SCREEN, last: str = "") -> bytes:
    return f"<html><body><h1>Title</h1>{first_screen}{CLOSE}{where}{CHECKS}{last}</body></html>".encode()


def make_doc_with_extra(extra_html: str) -> bytes:
    """A doc that passes every check, with this HTML added to the end of its first screen."""
    return make_doc(first_screen=FIRST_SCREEN + extra_html)


def problems(page: bytes, reviewed: bool = False, files: frozenset[str] | None = None) -> list[str]:
    return find_doc_problems(page, reviewed, "Sam", files)


FILES = frozenset({"src", "src/app", "src/app/run.py", "src/app/store.py", "tests", "tests/test_run.py"})
SINCE = "<h2>Changes since the last review</h2><details class='item'><summary>update</summary></details>"


def test_a_doc_in_the_specs_order_with_full_paths_passes() -> None:
    assert problems(make_doc(), files=FILES) == []
    assert problems(make_doc(last=SINCE), reviewed=True, files=FILES) == []


def test_changes_since_the_last_review_waits_for_the_owners_review_and_comes_last() -> None:
    (refused,) = problems(make_doc(last=SINCE))
    assert "Sam has not reviewed this PR yet" in refused
    early = make_doc(last=SINCE).replace(SINCE.encode(), b"").replace(b"<h2>Where", SINCE.encode() + b"<h2>Where")
    assert problems(early, reviewed=True) == [
        "'Where to look' comes after 'Changes since the last review', which is always the last h2"
    ]
    assert problems(make_doc(last=SINCE + SINCE), reviewed=True) == [
        "'Changes since the last review' is there 2 times; it is one section, the last h2"
    ]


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
    first = FIRST_SCREEN.encode()
    rest = b"<h2>Where to look</h2><h2>Checks</h2><ul><li>Passes.</li></ul>"
    open_heading = first + b"<h2>Notes<h2>What else could break</h2>" + rest
    assert problems(open_heading) == [], "a heading left open ends at the next one"
    since = first + b"<h2>What else could break</h2>" + rest + b"<h2>Changes since the last review"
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
    assert problems(b"<h2>What else could break</h2><![bogus]>")[0].startswith("its HTML cannot be read past line 1")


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
    bad = make_doc(WHERE.replace("tests/test_run.py", "~/x.py"), first_screen=NO_AFTER, last=SINCE)
    with pytest.raises(DocError) as refused:
        register(conn, tmp_path, bad)
    message = str(refused.value)
    assert message.startswith(f"{REF}: the doc was not registered, as ~/.claude/skills/bridge/review-doc.md asks:")
    assert message.count("\n- ") == 3 and "After:" in message and "~/x.py" in message
    assert read_registered_doc(conn, "Org/app", 7) is None
    register(conn, tmp_path, make_doc())
    with pytest.raises(DocError):
        register(conn, tmp_path, bad)
    assert read_registered_doc(conn, "Org/app", 7) == make_doc(), "a refused update keeps the doc registered before"
    with transaction(conn):
        conn.execute("UPDATE review_prs SET owner_reviewed_at = ?", (NOW,))
    register(conn, tmp_path, make_doc(last=SINCE))
    assert read_registered_doc(conn, "Org/app", 7) == make_doc(last=SINCE), "after the owner's review, and last"


def test_a_pr_on_the_format_trial_list_registers_without_the_format_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    source = tmp_path / "doc.html"
    source.write_bytes(b"<html><body><p>For: support engineers.</p><h2>Checks</h2></body></html>")
    with pytest.raises(DocError, match="first screen"), transaction(conn):
        register_doc(conn, REVIEWS_CONFIG, REF, source, NOW)
    trial_config = dataclasses.replace(REVIEWS_CONFIG, doc_format_trial_prs=(REF.removeprefix("pr:").upper(),))
    with transaction(conn):
        register_doc(conn, trial_config, REF, source, NOW)
    assert map_toml_to_config({"doc_format_trial_prs": ["Org/app#7"]}).doc_format_trial_prs == ("Org/app#7",)


FIELD = (
    '<details class="field" data-status="{}"><summary><span class="field-name">refund_reason</span></summary>'
    "<dl><dt>What it is</dt><dd>Why the order was refunded.</dd><dt>Who writes, who reads</dt><dd>form, report</dd>"
    "<dt>Limits</dt><dd>text</dd><dt>Example</dt><dd>arrived damaged</dd></dl></details>"
)
ENTITY = (
    '<dl class="entity"><dt>What it is</dt><dd>An order.</dd><dt>Where it lives</dt><dd>orders table</dd>'
    "<dt>Who creates or edits it</dt><dd>checkout</dd><dt>How it relates</dt><dd>belongs to a customer</dd></dl>"
)
CARDS = (
    '<h2>Fields</h2><section class="fields"><details class="fields-group" open><summary><code>OrderOut</code>'
    "</summary>" + ENTITY + '<div class="fields-list">{}</div></details></section>'
)


def test_fields_written_as_cards_with_a_status_each_pass() -> None:
    fields = "".join(FIELD.format(status) for status in ("new", "changed", "removed"))
    assert problems(make_doc(last=CARDS.format(fields)), files=FILES) == []
    readers = "<h2>Fields</h2><table><tr><th>Reader</th><th>Reads</th></tr></table>" + CARDS.format(FIELD.format("new"))
    assert problems(make_doc(last=readers), files=FILES) == [], "a table that lists no fields may stay"
    later = "<h2>Notes</h2><table><tr><th>Field</th><th>Meaning</th></tr></table>"
    assert problems(make_doc(last=later), files=FILES) == [], "only Fields is held to cards"


def test_a_fields_group_without_its_entity_explained_is_refused() -> None:
    cards = CARDS.format(FIELD.format("new"))
    refusal = (
        "Fields has 1 group(s) that do not explain their entity (OrderOut); each group opens with "
        '<dl class="entity"> whose <dt> labels are exactly: What it is, Where it lives, Who creates or edits it, '
        "How it relates"
    )
    assert problems(make_doc(last=cards.replace(ENTITY, "")), files=FILES) == [refusal]
    assert problems(make_doc(last=cards.replace("<dt>Where it lives</dt><dd>orders table</dd>", "")), files=FILES) == [
        refusal
    ]
    assert problems(make_doc(last=cards.replace('<dl class="entity">', "<dl>")), files=FILES) == [refusal]


def test_the_fields_example_in_the_spec_passes_the_check() -> None:
    spec = (Path(review_doc_check.__file__).parents[2] / "agent/skills/bridge/review-doc.md").read_text()
    example = spec.split("Card markup:", 1)[1].split("```html\n", 1)[1].split("```", 1)[0]
    assert problems(make_doc(last=example), files=FILES) == []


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
    (refused,) = problems(make_doc().replace(b"<h1>Title</h1>", b"<h1>Title</h1>" + OLD_STRIP.encode()))
    assert refused.startswith('it has a verdict strip (<dl class="verdict">); remove it')
    (folded,) = problems(make_doc(where=f"<details><summary>V</summary>{OLD_STRIP}</details>" + WHERE))
    assert folded.startswith("it has a verdict strip"), "anywhere in the doc"


def test_a_folds_summary_starts_with_the_point_not_an_id() -> None:
    fold = "<details class='item'><summary>{}</summary><p>body</p></details>"
    ids = "".join(fold.format(f"D{n}. Metrics capped at 12") for n in range(1, 6))
    assert problems(make_doc(where=ids + WHERE)) == [
        "5 fold summaries start with an id (D1., D2., D3., D4., …); start each with its point, the id after it if kept"
    ]
    for fine in ("Metrics capped at 12 (D3)", "S3 bucket kept", "2. Plan"):
        assert problems(make_doc(where=fold.format(fine) + WHERE)) == [], fine


def test_markup_that_hides_or_breaks_a_part_is_read_as_a_browser_shows_it() -> None:
    fold = "<details class='item'><summary>{}</summary><p>body</p></details>"
    for refused in ("D3 — Metrics capped", "D100. Metrics capped"):
        assert problems(make_doc(where=fold.format(refused) + WHERE))[0].startswith("1 fold summaries start"), refused


def test_a_folded_fields_is_folded() -> None:
    table = "<table><tr><th>Field</th><th>What</th><th>Why</th><th>Limits</th><th>Example</th></tr></table>"
    folded = f"<details><summary>More</summary><h2>Fields</h2>{table}</details>"
    assert problems(make_doc(last=folded))[0].startswith("Fields has 1 table(s) of fields")


def body_problems(text: str) -> list[str]:
    return problems(make_doc(last=text))


def run_standalone(tmp_path: Path, page: bytes, *args: str) -> subprocess.CompletedProcess[str]:
    """As a host without guild runs it: the lone file copied elsewhere, no site-packages, no bridge package."""
    checker = tmp_path / "skill" / "review_doc_check.py"
    checker.parent.mkdir(exist_ok=True)
    shutil.copy(Path(review_doc_check.__file__), checker)
    doc = tmp_path / "doc.html"
    doc.write_bytes(page)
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
    bare = make_doc(WHERE.replace("src/app/run.py", "run.py"), first_screen=NO_AFTER)

    done = run_standalone(tmp_path, bare, "--repo", str(repo))

    assert done.returncode == 1, done.stderr
    expected = find_doc_problems(bare, False, "the owner", FILES)
    assert len(expected) == 2
    assert done.stdout.splitlines() == [f"- {problem}" for problem in expected]
    done = run_standalone(tmp_path, make_doc(), "--repo", str(repo))
    assert (done.returncode, done.stdout.strip()) == (
        0,
        "passes the checks it ran; not run: the screenshot and sandbox checks of a UI change (no guild config file "
        "here); other PR numbers (pass --pr)",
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
        "passes the checks it ran; not run: the screenshot and sandbox checks of a UI change (reading guild's config "
        "needs Python 3.11 or newer)",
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
    for name in SHOTS:
        (tmp_path / name).write_bytes(b"\x89PNG-bytes")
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


UI = ("web/**", "admin/src/**")
SHOT = '<p><img src="before.png" alt="the screen today"><img src="after.png" alt="the new button"></p>'
SHOTS = ["before.png", "after.png"]
ONE_SHOT = '<p><img src="before.png" alt="the screen today"></p>'


def test_a_pr_that_changes_ui_code_needs_a_before_and_an_after_raster_screenshot_beside_the_doc() -> None:
    page = make_doc().decode()
    find = review_doc_check.find_screenshot_problems
    web = ["web/app/Button.tsx"]
    (refused,) = find(page, ["web/app/Button.tsx", "web/a.css"], UI, [])
    assert refused.startswith("the PR changes UI code (web/app/Button.tsx and 1 more) but the doc has no screenshot")
    assert "before and after" in refused and "Playwright in a hidden window" in refused
    assert "an svg, a data: image or a missing file" in refused
    (one,) = find(page.replace("</body>", f"{ONE_SHOT}</body>"), web, UI, SHOTS)
    assert "has 1 visible screenshot(s): it needs two" in one and "before and after" in one
    assert find(page.replace("</body>", f"{SHOT}</body>"), web, UI, SHOTS) == []


def test_screenshots_inside_a_closed_fold_do_not_count_but_those_outside_or_in_an_open_fold_do() -> None:
    page = make_doc().decode()
    find = review_doc_check.find_screenshot_problems
    web = ["web/app/Button.tsx"]
    folded = page.replace("</body>", f"<details><summary>Screens</summary>{SHOT}</details></body>")
    (refused,) = find(folded, web, UI, SHOTS)
    assert "has 0 visible screenshot(s)" in refused
    nested = page.replace("</body>", f"<details open><details><summary>s</summary>{SHOT}</details></details></body>")
    assert len(find(nested, web, UI, SHOTS)) == 1
    one_out = folded.replace("</body>", '<img src="before.png"></body>')
    assert "has 1 visible screenshot(s)" in find(one_out, web, UI, SHOTS)[0]
    both = folded.replace("</body>", f'{ONE_SHOT}<img src="other.png"></body>')
    assert find(both, web, UI, [*SHOTS, "other.png"]) == []
    opened = page.replace("</body>", f"<details open><summary>Screens</summary>{SHOT}</details></body>")
    assert find(opened, web, UI, SHOTS) == []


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


def test_changed_files_that_cannot_be_read_are_reported_when_ui_paths_are_set() -> None:
    page = make_doc().decode()
    unreadable: list[list[str] | None] = [None, []]
    for changed in unreadable:
        (refused,) = review_doc_check.find_screenshot_problems(page, changed, UI, SHOTS)
        assert "changed files cannot be read" in refused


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


def test_line_counts_that_cannot_be_read_are_reported_when_ui_paths_are_set() -> None:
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
        bad_shots = SHOT.replace("before.png", bad).replace("after.png", bad)
        source.write_bytes(make_doc().replace(b"</body>", bad_shots.encode() + b"</body>"))
        (tmp_path / "shot.svg").write_text("<svg/>")
        (tmp_path / "shot.gif").write_bytes(b"GIF89a")
        with pytest.raises(DocError, match="has no screenshot"), transaction(conn):
            register_doc(conn, config, REF, source, NOW)
    source.write_bytes(make_doc().replace(b"</body>", ONE_SHOT.encode() + b"</body>"))
    (tmp_path / "before.png").write_bytes(b"\x89PNG-bytes")
    with pytest.raises(DocError, match="has 1 visible screenshot"), transaction(conn):
        register_doc(conn, config, REF, source, NOW)
    source.write_bytes(make_doc().replace(b"</body>", SHOT.encode() + b"</body>"))
    (tmp_path / "after.png").write_bytes(b"\x89PNG-bytes")
    with transaction(conn):
        register_doc(conn, config, REF, source, NOW)
    with transaction(conn):
        conn.execute("UPDATE review_prs SET wt_path = ''")
    with transaction(conn):
        _, unchecked = register_doc(conn, config, REF, source, NOW)
    assert "changed files cannot be read" in unchecked[0]


def test_a_pr_with_no_review_worktree_is_checked_from_the_paths_the_queue_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    conn = setup_pr(tmp_path)
    config = dataclasses.replace(REVIEWS_CONFIG, review_ui_paths=("src/app/*",))
    source = tmp_path / "doc.html"
    source.write_bytes(make_doc())

    def register_with_files(files: str) -> list[str]:
        with transaction(conn):
            conn.execute("UPDATE review_prs SET wt_path = '', files = ?", (files,))
            return register_doc(conn, config, REF, source, NOW)[1]

    register_with_files('[".github/workflows/ci.yml", "tests/test_run.py"]')
    with pytest.raises(DocError, match="has no screenshot"):
        register_with_files('["src/app/run.py"]')
    source.write_bytes(make_doc().replace(b"</body>", SHOT.encode() + b"</body>"))
    for name in SHOTS:
        (tmp_path / name).write_bytes(b"\x89PNG-bytes")
    (unchecked,) = register_with_files('["src/app/run.py"]')
    assert "line counts cannot be read" in unchecked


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


def test_the_first_screen_has_the_five_labels_in_order_in_few_words_and_the_line_counts() -> None:
    assert problems(make_doc()) == []
    (missing,) = problems(make_doc(first_screen=NO_AFTER))
    assert missing.startswith(
        "the first screen, the paragraphs before the first h2, has no paragraph that starts with After:"
    )
    swapped = FIRST_SCREEN.replace("For:", "TMP:").replace("After:", "For:").replace("TMP:", "After:")
    assert "labels out of order" in problems(make_doc(first_screen=swapped))[0]
    (long,) = problems(make_doc(first_screen=FIRST_SCREEN + "<p>" + "word " * 200 + "</p>"))
    assert long.startswith("the first screen has 2") and "words in its paragraphs, over 170" in long
    (no_counts,) = problems(make_doc(first_screen=FIRST_SCREEN.replace("Lines changed: 940 production", "About 940")))
    assert no_counts.startswith("its first screen has no 'Lines changed: <n> production \u00b7 <n> tests'")


def test_an_in_short_or_user_story_section_after_the_first_screen_is_refused() -> None:
    for title in ("In short", "User story"):
        mixed = make_doc(last=f"<h2>{title}</h2><p>Old summary.</p>")
        assert [p for p in problems(mixed, files=FILES) if "replaced by the first screen" in p] == [
            f"'{title}' is replaced by the first screen: For, Problem today, After, Size and risk"
        ]


def test_you_decide_is_optional_and_sits_between_after_and_size_and_risk() -> None:
    without = FIRST_SCREEN.replace("<p><b>You decide:</b> Check that only support leads see the reason.</p>", "")
    assert problems(make_doc(first_screen=without), files=FILES) == []
    decide = "<p><b>You decide:</b> Check that only support leads see the reason.</p>"
    before_after = without.replace("<p><b>After:</b>", decide + "<p><b>After:</b>")
    (refused,) = problems(make_doc(first_screen=before_after), files=FILES)
    assert "out of order" in refused and "between After: and Size and risk:" in refused
    after_size = without + decide
    assert len(problems(make_doc(first_screen=after_size), files=FILES)) == 1


ANNOUNCED = FIRST_SCREEN.replace(
    "Check that only support leads see the reason.", "Two questions, at the end of this page."
)
QUESTIONS = "<h2>Questions for you</h2><h3>1. Who sees the reason?</h3><p>Leads only, or everyone? My pick: leads.</p>"


@pytest.mark.parametrize(
    ("first_screen", "last", "lacks"),
    [
        (ANNOUNCED, QUESTIONS, None),
        (ANNOUNCED, "", "has no 'Questions for you' h2"),
        (FIRST_SCREEN, QUESTIONS, "does not say so"),
        (FIRST_SCREEN.replace("Check that only support", "Should only support"), "", None),
        (
            FIRST_SCREEN.replace("see the reason.</p><p><b>Size", "see the reason?</p><p><b>Size"),
            "",
            "before the reader",
        ),
        (FIRST_SCREEN.replace("Check that", "My pick: check that"), "", "before the reader"),
        (FIRST_SCREEN.replace("Check that", "whether to wait. I recommend that"), "", "before the reader"),
        (ANNOUNCED, f"<details><summary>More</summary>{QUESTIONS}</details>", "in a fold"),
        (ANNOUNCED, QUESTIONS.replace("Questions for", "<span>Questions</span>&nbsp;for"), None),
        (ANNOUNCED, "<h2>Questions for you</h2>", "shows no question"),
        (FIRST_SCREEN.replace("Check that", "Check that https://app.test/a?b=1 opens and that"), "", None),
        (ANNOUNCED, QUESTIONS + "<h2>Rollout</h2><p>One step.</p>", "'Rollout' comes after"),
    ],
)
def test_questions_stand_at_the_end_and_the_first_screen_only_says_so(
    first_screen: str, last: str, lacks: str | None
) -> None:
    found = problems(make_doc(first_screen=first_screen, last=last), files=FILES)
    assert found == [] if lacks is None else any(lacks in problem for problem in found)


def test_changes_since_the_last_review_may_follow_the_questions() -> None:
    assert problems(make_doc(first_screen=ANNOUNCED, last=QUESTIONS + SINCE), reviewed=True, files=FILES) == []


def test_a_line_or_section_that_opens_with_nothing_to_decide_or_none_is_refused() -> None:
    filler = FIRST_SCREEN.replace("Check that only", "Nothing to decide. Check that only")
    (refused,) = problems(make_doc(first_screen=filler), files=FILES)
    assert "is filler" in refused and "You decide: Nothing to decide" in refused
    for text in ("None", "N/A.", "Nothing here", "No changes", "Not applicable: x", "none - nothing"):
        (refused,) = problems(make_doc(last=f"<h2>Sandbox</h2><p>{text}</p>"), files=FILES)
        assert refused.startswith("the section 'Sandbox' says")
    for fine in (
        "None of the callers read it.",
        "No changes to the export format are needed here.",
        "Nothing else reads it.",
    ):
        assert problems(make_doc(last=f"<h2>Sandbox</h2><p>{fine}</p>"), files=FILES) == []


def test_what_else_could_break_shows_at_most_three_bullets_outside_a_fold() -> None:
    bullets = "".join(f"<li>Support lead {n} sees the reason.</li>" for n in range(3))
    three = make_doc().replace(
        b"<p>Nothing else reads the reason.</p>",
        f"<ul>{bullets}</ul><details><summary>Callers</summary><ul>{bullets}</ul></details>".encode(),
    )
    assert problems(three, files=FILES) == []
    four = make_doc().replace(b"<p>Nothing else reads the reason.</p>", f"<ul>{bullets}<li>Four.</li></ul>".encode())
    (refused,) = problems(four, files=FILES)
    assert refused.startswith("What else could break has 4 visible bullets, over 3")


def test_how_to_test_has_no_code_block_and_no_shell_command() -> None:
    steps = "<h2>How to test</h2><ol><li>Open <code>/orders/1001</code> \u2192 the page shows a reason.</li></ol>"
    assert problems(make_doc(last=steps), files=FILES) == []
    block = "<h2>How to test</h2><ol><li>Run it:<pre>echo hi</pre></li></ol>"
    (refused,) = problems(make_doc(last=block), files=FILES)
    assert refused.startswith("How to test has a code block")
    for command in ("curl -s $HOST/health", "uv run pytest", "./run.sh", "git push", "$ kubectl get pods"):
        (refused,) = problems(make_doc(last=f"<h2>How to test</h2><p><code>{command}</code></p>"), files=FILES)
        assert refused.startswith("How to test has the command")
    elsewhere = "<h2>Checks notes</h2><p><code>curl -s $HOST/health</code></p><pre>x</pre>"
    assert problems(make_doc(last=elsewhere), files=FILES) == []


def test_a_password_or_the_sandbox_logins_marker_in_the_html_is_refused() -> None:
    marker = "<!-- sandbox-logins -->admin@example.test<!-- /sandbox-logins -->"
    tagged = ("<p><b>Password:</b> hunter2</p>", "<p>Password: <code>hunter2</code></p>")
    for leak in (marker, "<p>Login: admin, Password: hunter2</p>", "<p>password=abc123</p>", *tagged):
        (refused,) = problems(make_doc(last=leak), files=FILES)
        assert refused.startswith("the HTML has a password or the sandbox-logins marker")
    placeholders = (
        "<p>Set <code>?password=</code>, or password=&lt;value&gt;, or password=\u2026 or the password field.</p>"
    )
    placeholders += "<p>Never a password: the card has it.</p>"
    assert problems(make_doc(last=placeholders), files=FILES) == []


def test_a_visible_how_it_works_before_what_else_could_break_passes() -> None:
    diagram = "<h2>How it works</h2><p>Before and after.</p><svg><text style='font-size:14px'>a</text></svg>"
    page = make_doc().replace(b"<h2>What else could break", diagram.encode() + b"<h2>What else could break")
    assert problems(page, files=FILES) == []


def test_how_it_works_comes_right_after_the_first_screen() -> None:
    late = make_doc().replace(b"<h2>Where to look", b"<h2>How it works</h2><p>Before and after.</p><h2>Where to look")
    (refused,) = problems(late, files=FILES)
    assert refused.startswith("'How it works' is not the first h2; it comes right after the first screen")


def test_checks_is_one_visible_list_of_at_most_six_items_with_no_h3() -> None:
    def with_checks(html: str) -> list[str]:
        return problems(make_doc().replace(CHECKS.encode(), html.encode()), files=FILES)

    items = "".join(f"<li>Fact {n}.</li>" for n in range(6))
    assert with_checks(f"<h2>Checks</h2><ul>{items}</ul>") == []
    (long,) = with_checks(f"<h2>Checks</h2><ul>{items}<li>Seventh.</li></ul>")
    assert long.startswith("Checks has 7 list items, over 6")
    (folded,) = with_checks("<h2>Checks</h2><details><summary>All pass</summary><ul><li>One.</li></ul></details>")
    assert folded.startswith("Checks is inside a <details> fold")
    (in_fold,) = with_checks("<details><summary>More</summary><h2>Checks</h2><ul><li>One.</li></ul></details>")
    assert in_fold.startswith("Checks is inside a <details> fold")
    (parts,) = with_checks("<h2>Checks</h2><h3>Tests</h3><ul><li>One.</li></ul>")
    assert parts.startswith("Checks has 1 h3 part(s)")
    (bare,) = with_checks("<h2>Checks</h2><p>All pass.</p>")
    assert bare.startswith("Checks has no visible list")
    (missing,) = with_checks("")
    assert missing.startswith("it has no 'Checks' h2")


def test_old_checks_lines_and_loose_tests_reviews_verified_sections_are_not_asked_for() -> None:
    old = "<h2>Tests</h2><p>ok</p><h2>Reviews</h2><p>ok</p>"
    assert problems(make_doc(last=old), files=FILES) == []


def test_sub_bullets_in_checks_do_not_count_toward_the_six() -> None:
    sub = "<ul><li>a</li><li>b</li><li>c</li></ul>"
    html = f"<h2>Checks</h2><ul><li>One.{sub}</li><li>Two.</li><li>Three.</li><li>Four.</li></ul>"
    assert problems(make_doc().replace(CHECKS.encode(), html.encode()), files=FILES) == []


def test_a_pr_that_only_removes_ui_lines_needs_no_screenshot_or_sandbox(tmp_path: Path) -> None:
    """An unused export client of 167 lines was dropped, no screen changed, and the doc was refused for lacking
    before-and-after screenshots and a sandbox."""
    repo, first = make_worktree(tmp_path)
    (repo / "web").mkdir()
    (repo / "web" / "client.ts").write_text("".join(f"line {n}\n" for n in range(150)))
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "client", cwd=repo)
    base = git("rev-parse", "HEAD", cwd=repo)
    git("rm", "-q", "web/client.ts", cwd=repo)
    git("commit", "-qm", "drop the unused client", cwd=repo)
    page = make_doc().decode()

    removed = review_doc_check.find_change_problems(page, [], repo, base, "HEAD", UI, ())
    (repo / "web").mkdir()
    (repo / "web" / "client.ts").write_text("one\n")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "a new line", cwd=repo)
    added, _ = review_doc_check.find_change_problems(page, [], repo, base, "HEAD", UI, ())

    assert removed == ([], []) and first
    assert any("screenshot" in problem for problem in added)


@pytest.mark.parametrize(
    ("section", "lacks"),
    [
        ("", "has no visible 'Design' section"),
        ("<h2>Design</h2><p>No design: </p>", "pictures"),
        ("<h2>Design</h2><p><b>No design</b>: copy fix</p>", None),
        ("<h2 hidden>Design</h2><p>No design: copy fix</p>", "has no visible"),
        ("<details><summary>x</summary><h2>Design</h2><p>No design: copy fix</p></details>", "has no visible"),
        ("<h2>Design decisions</h2><p>why</p><h2>Design</h2><p>No design: copy fix</p>", None),
        ("<h2>Design system</h2><p>No design: copy fix</p>", "has no visible"),
        ("<h2>Design</h2><p>No design: the text of one error changed.</p>", None),
        ("<h2>Design</h2><details><summary>x</summary><p>No design: the text of one error.</p></details>", "pictures"),
        ('<h2>Design</h2><figure><img src="ours.png"></figure><p>Differences: none seen</p>', "pictures"),
        ('<h2>Design</h2><img src="ours.png"><img src="gone.png"><p>Differences: none seen</p>', "pictures"),
        (
            '<h2>Design</h2><figure><img src="ours.png"><img src="hers.png"><figcaption>Closed</figcaption></figure>'
            "<p>Differences: none seen</p>",
            None,
        ),
        (
            '<h3>Her screen and ours</h3><img src="ours.png"><img src="hers.png"><p>Differences. Not agreed.</p>',
            None,
        ),
        ('<h2>Design</h2><figure><img src="ours.png"><img src="hers.png"></figure>', "'Differences:'"),
        (
            '<h3>Design: hers and ours</h3><figure><img src="ours.png"><img src="hers.png"></figure>'
            "<p><b>Differences:</b> none seen</p><h2>Sandbox</h2>",
            None,
        ),
        (
            '<h2>Design</h2><p>later</p><h2>Checks</h2><img src="ours.png"><img src="hers.png"><p>Differences: x</p>',
            "pict",
        ),
    ],
)
def test_a_pr_that_changes_screens_shows_each_state_beside_the_design_or_says_there_is_none(
    section: str, lacks: str | None
) -> None:
    found = review_doc_check.find_design_problems(section, ["web/Button.tsx"], UI, ["ours.png", "hers.png"])

    assert bool(found) == (lacks is not None)
    assert lacks is None or (lacks in found[0] and "No design: <why>" in found[0])


def test_a_pr_without_a_changed_component_needs_no_design_section() -> None:
    for changed in (None, [], ["api/run.py"], ["web/Button.test.tsx"], ["web/style.css"], ["web/fixtures/a.tsx"]):
        assert review_doc_check.find_design_problems("", changed, UI, []) == [], changed


def test_the_design_section_is_asked_for_only_when_the_install_turns_it_on() -> None:
    page, files = make_doc().decode(), ["web/Button.tsx"]

    off, _ = review_doc_check.find_change_problems(page, [], None, "main", "HEAD", UI, (), files)
    on, _ = review_doc_check.find_change_problems(page, [], None, "main", "HEAD", UI, (), files, design_section=True)

    assert [p for p in on if p not in off] == review_doc_check.find_design_problems(page, files, UI, [])


def test_the_line_that_there_is_no_design_passes_the_other_rules() -> None:
    line = b"<h2>Design</h2><p>No design: the text of one error changed.</p>"
    plain, added = make_doc(), make_doc().replace(b"<h2>Checks", line + b"<h2>Checks")

    assert added != plain
    assert find_doc_problems(added, False, "the owner", None) == find_doc_problems(plain, False, "the owner", None)


BEST_PLACE = "<p><b>Best place, ignoring ownership:</b> here. Refund reasons already live in this service.</p>"


def test_the_best_place_line_is_visible_and_goes_on_with_a_sentence() -> None:
    without = FIRST_SCREEN.replace(BEST_PLACE, "")
    for extra in (
        "",
        f"<details><summary>Where</summary>{BEST_PLACE}</details>",
        f"<div hidden>{BEST_PLACE}</div>",
        f"<!--{BEST_PLACE}-->",
        "<p><b>Best place, ignoring ownership:</b></p><p>It is in this service.</p>",
        "<p><b>Best place, ignoring ownership:</b> this service.</p>",
        "<p><b>Best place, ignoring ownership:</b> None, nothing to say here.</p>",
    ):
        refused = problems(make_doc(first_screen=without + extra))
        assert len(refused) == 1 and "no visible line that starts 'Best place" in refused[0], extra
    for extra in (
        BEST_PLACE,
        f"<h2>How it works</h2>{BEST_PLACE}",
        "<div>Intro<br>Best place, ignoring ownership: the billing service, not this one.</div>",
    ):
        assert problems(make_doc(first_screen=without + extra)) == [], extra


def test_the_best_place_line_does_not_count_toward_the_first_screens_words() -> None:
    long_line = BEST_PLACE.replace("</p>", " It is there." * 100 + "</p>")
    assert problems(make_doc(first_screen=FIRST_SCREEN.replace(BEST_PLACE, long_line))) == []
