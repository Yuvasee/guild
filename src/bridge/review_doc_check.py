"""The checks `guild review doc` runs on a review doc. Standard library only: a host without guild runs this file
as it is, `python3 review_doc_check.py <doc.html>`, from the copy bridge puts in its bridge skill folder."""

import argparse
import fnmatch
import html
import os
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

CHANGES_SINCE = "Changes since the last review"
_CHANGES_SINCE_RE = re.compile(r"\bsince (?:the |your |my )?(?:last |previous )?review\b", re.I)
_WHERE_TO_LOOK_RE = re.compile(r"^\W*where to look\b", re.I)
_NOT_FROM_ROOT_RE = re.compile(r"^(?:/|~|…)|(?:^|/)\.{1,3}(?:/|$)")
_LINE_SUFFIX_RE = re.compile(r":\d[\d,\s\u2013-]*$")
_FIELDS_RE = re.compile(r"^[\W\d]*fields\b", re.I)
_FIELD_COLUMN_RE = re.compile(r"^\W*fields?\b", re.I)
_FIELD_PARTS = {
    "What": re.compile(r"\bwhat\b|\bmean|\bdescription\b", re.I),
    "Why": re.compile(r"\bwhy\b|\bwrit|\bread", re.I),
    "Limits": re.compile(r"\blimit|\ballowed\b|\bconstraint|\btype\b", re.I),
    "Example": re.compile(r"\bexamples?\b", re.I),
}
CHECKS = "Checks"
_OWN_CHECKS_RE = re.compile(r"^[\W\d]*checks\b", re.I)
_SUMMARY_ID_RE = re.compile(r"^\W*[A-Z]{1,2}\d{1,3}(?:[.:)]|\s+[-\u2013\u2014])\s")
_CLOSE_BREAK = "What else could break"
_CLOSE_BREAK_RE = re.compile(r"^[\W\d]*what else could break\b", re.I)
FIRST_SCREEN_LABELS = ("For:", "Problem today:", "After:", "Size and risk:")
DECIDE_LABEL = "You decide:"
QUESTIONS = "Questions for you"
FIRST_SCREEN_MAX_WORDS = 170
BEST_PLACE_LABEL = "Best place, ignoring ownership:"
BEST_PLACE_EXAMPLE = f"'{BEST_PLACE_LABEL} here. Sign-in rules already live in this service.'"
BEST_PLACE_MIN_WORDS = 4
_LINE_END = "\u2029"
_LINES_CHANGED = "Lines changed: <n> production \u00b7 <n> tests"
_LINES_CHANGED_RE = re.compile(r"Lines changed: \d[\d,]* production \u00b7 \d[\d,]* tests")
_INLINE_TAGS = frozenset(
    {
        "a",
        "abbr",
        "b",
        "code",
        "em",
        "i",
        "ins",
        "kbd",
        "mark",
        "s",
        "samp",
        "small",
        "span",
        "strong",
        "sub",
        "sup",
        "u",
    }
)
_HIDDEN_TAGS = frozenset({"script", "style", "template", "textarea"})
_ROW_TAGS = ("li", "tr")
_UNREAD_TAGS = _HIDDEN_TAGS | {"svg", "pre"}
_BODY_UNREAD_TAGS = _UNREAD_TAGS | {"title"}
_BLOCK_TAG_RE = re.compile(
    r"p|li|[uo]l|t[dhr]|table|div|summary|details|fig(?:ure|caption)|blockquote|d[dt]|h[13-6]|section|hr"
)
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])[\"')\]\u201d\u2019]*\s+(?=\S)")
_ABBREVIATION_END_RE = re.compile(r"(?:\b(?:e\.g|i\.e|vs|etc|cf|approx|no|nr|incl)\.)$", re.I)
_WORD_RE = re.compile(r"\S*\w\S*")


class _DocOutline(HTMLParser):
    """The doc's h2 texts, and the path in each row (li or tr) of Where to look: the row's first <code>. A missing end
    tag ends its element where a browser would, at the next heading, row or the end of the file."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.headings: list[str] = []
        self.rows: list[str | None] = []
        self._hidden = 0
        self._heading: list[str] | None = None
        self._open_rows: list[int] = []
        self._code: list[str] | None = None
        self._code_row = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif self._hidden:
            return
        elif tag == "h2":
            self._end_code()
            self._end_heading()
            self._open_rows = []
            self._heading = []
        elif not self._in_where_to_look():
            return
        elif tag in _ROW_TAGS:
            self._end_code()
            self.rows.append(None)
            self._open_rows.append(len(self.rows) - 1)
        elif tag == "code" and self._code is None and self._open_rows and self.rows[self._open_rows[-1]] is None:
            self._code = []
            self._code_row = self._open_rows[-1]

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif self._hidden:
            return
        elif tag == "h2":
            self._end_heading()
        elif tag == "code":
            self._end_code()
        elif tag in _ROW_TAGS and self._open_rows:
            self._end_code()
            self._open_rows.pop()

    def handle_data(self, data: str) -> None:
        if self._hidden:
            return
        if self._heading is not None:
            self._heading.append(data)
        if self._code is not None:
            self._code.append(data)

    def close(self) -> None:
        super().close()
        self._end_code()
        self._end_heading()

    def _end_heading(self) -> None:
        if self._heading is not None:
            self.headings.append(" ".join("".join(self._heading).split()))
            self._heading = None

    def _end_code(self) -> None:
        if self._code is not None:
            self.rows[self._code_row] = "".join(self._code).strip() or None
            self._code = None

    def _in_where_to_look(self) -> bool:
        return self._heading is None and bool(self.headings) and bool(_WHERE_TO_LOOK_RE.match(self.headings[-1]))


class _FieldsPart(HTMLParser):
    """Under the Fields h2: the tables whose header row names a field column, and per details.field its summary text,
    its data-status and the dt labels of its details; per details.fields-group its summary text and the dt labels of
    its dl.entity."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables = 0
        self.fields: list[tuple[str, str | None, list[str]]] = []
        self.groups: list[tuple[str, list[str]]] = []
        self._group: tuple[list[str], list[str]] | None = None
        self._group_depth = 0
        self._in_group_summary = False
        self._in_entity = False
        self._hidden = 0
        self._heading: list[str] | None = None
        self._in_fields = False
        self._header: list[str] | None = None
        self._cell: list[str] | None = None
        self._field: tuple[list[str], str | None, list[str]] | None = None
        self._field_depth = 0
        self._details = 0
        self._in_summary = False
        self._dt: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif self._hidden:
            return
        elif tag == "h2":
            self._end_header()
            self._heading, self._in_fields = [], False
        elif not self._in_fields:
            return
        elif tag == "table":
            self._end_header()
            self._header = []
        elif tag in ("th", "td") and self._header is not None:
            self._end_cell()
            self._cell = []
        elif tag == "tr" and self._header:
            self._end_header()
        elif tag == "details":
            self._details += 1
            classes = (dict(attrs).get("class") or "").split()
            if self._field is None and "field" in classes:
                self._field, self._field_depth = ([], dict(attrs).get("data-status"), []), self._details
            elif self._group is None and "fields-group" in classes:
                self._group, self._group_depth = ([], []), self._details
        elif tag == "summary" and self._field is not None and not self._field[0]:
            self._in_summary = True
        elif tag == "summary" and self._group is not None and self._field is None and not self._group[0]:
            self._in_group_summary = True
        elif tag == "dl" and self._group is not None and self._field is None:
            self._in_entity = "entity" in (dict(attrs).get("class") or "").split()
        elif tag in ("dt", "dd") and (self._field is not None or self._in_entity):
            self._end_dt()
            self._dt = [] if tag == "dt" else None

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif self._hidden:
            return
        elif tag == "h2" and self._heading is not None:
            self._in_fields = bool(_FIELDS_RE.match(" ".join("".join(self._heading).split())))
            self._heading = None
        elif tag in ("th", "td"):
            self._end_cell()
        elif tag in ("tr", "thead", "table"):
            self._end_header()
        elif tag == "summary":
            self._in_summary = self._in_group_summary = False
        elif tag in ("dt", "dl"):
            self._end_dt()
            if tag == "dl":
                self._in_entity = False
        elif tag == "details" and self._details:
            self._end_dt()
            if self._group is not None and self._details == self._group_depth:
                self.groups.append((" ".join("".join(self._group[0]).split()), self._group[1]))
                self._group = None
            if self._field is not None and self._details == self._field_depth:
                self.fields.append((" ".join("".join(self._field[0]).split()), self._field[1], self._field[2]))
                self._field = None
            self._details -= 1

    def handle_data(self, data: str) -> None:
        if self._hidden:
            return
        if self._heading is not None:
            self._heading.append(data)
        if self._cell is not None:
            self._cell.append(data)
        if self._in_summary and self._field is not None:
            self._field[0].append(data)
        if self._in_group_summary and self._group is not None:
            self._group[0].append(data)
        if self._dt is not None:
            self._dt.append(data)

    def close(self) -> None:
        super().close()
        self._end_header()

    def _end_header(self) -> None:
        self._end_cell()
        if self._header:
            self.tables += any(map(_FIELD_COLUMN_RE.match, self._header))
        self._header = None

    def _end_dt(self) -> None:
        if self._dt is not None:
            label = " ".join("".join(self._dt).split())
            if self._in_entity and self._group is not None:
                self._group[1].append(label)
            elif self._field is not None:
                self._field[2].append(label)
        self._dt = None

    def _end_cell(self) -> None:
        if self._cell is not None and self._header is not None:
            self._header.append(" ".join("".join(self._cell).split()))
        self._cell = None


FIELD_STATUSES = ("new", "changed", "removed")
ENTITY_LABELS = ("What it is", "Where it lives", "Who creates or edits it", "How it relates")


def find_fields_problems(page: str) -> list[str]:
    """Fields is a card per model and a chip per field, not a table: the owner scans every changed field at once and
    opens one in place. Each field says whether it is new, changed or removed, as the author read it from the diff."""
    part = _FieldsPart()
    part.feed(page)
    part.close()
    problems: list[str] = []
    if part.tables:
        problems.append(
            f'Fields has {part.tables} table(s) of fields; write them as cards: <section class="fields">, a '
            '<details class="fields-group"> per model titled by its code name, a <details class="field" '
            'data-status="new|changed|removed"> per field with a <dl> (review-doc.md, Fields)'
        )
    unmarked = [name or "(no summary)" for name, status, _ in part.fields if status not in FIELD_STATUSES]
    if unmarked:
        problems.append(
            f"Fields has {len(unmarked)} field(s) with no data-status new, changed or removed "
            f"({_list_some(unmarked)}); write each from the diff"
        )
    lacking = [
        f"{name or '(no summary)'}: no {' / '.join(missing)}"
        for name, _, labels in part.fields
        if (missing := [key for key, label in _FIELD_PARTS.items() if not any(map(label.search, labels))])
    ]
    if lacking:
        problems.append(
            f"Fields has {len(lacking)} field(s) whose <dl> lacks a part ({_list_some(lacking)}); each says what it "
            "is, why it is needed (who writes, who reads), its limits and a realistic example, a <dt> each"
        )
    unexplained = [name[:60] or "(no summary)" for name, labels in part.groups if not _has_entity_labels(labels)]
    if unexplained:
        problems.append(
            f"Fields has {len(unexplained)} group(s) that do not explain their entity ({_list_some(unexplained)}); "
            'each group opens with <dl class="entity"> whose <dt> labels are exactly: ' + ", ".join(ENTITY_LABELS)
        )
    return problems


def _has_entity_labels(labels: list[str]) -> bool:
    return sorted(label.casefold() for label in labels) == sorted(label.casefold() for label in ENTITY_LABELS)


def _list_some(items: list[str], most: int = 4) -> str:
    return ", ".join(items[:most]) + (", …" if len(items) > most else "")


_PR_NUMBER_RE = re.compile(r"(?<![\w#&/])(?:([\w.-]+/[\w.-]+))?#(\d+)\b")
_PULL_PATH_RE = re.compile(r"^/(?:repos/)?([\w.-]+/[\w.-]+)/pulls?/(\d+)(?:/|$)")
_GITHUB_HOSTS = frozenset({"github.com", "www.github.com", "api.github.com"})
_QUOTED_TAGS = frozenset({"code", "samp", "kbd", "pre"})
_RUN_ON_TAGS = frozenset(
    {"a", "abbr", "b", "em", "i", "ins", "mark", "s", "small", "span", "strong", "sub", "sup", "u", "wbr"}
)


def map_link_to_pr(href: str) -> tuple[str, int] | None:
    """owner/repo and number of a GitHub pull request link (the web page or the API); None for anything else."""
    try:
        parts = urlsplit(href.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.netloc and host not in _GITHUB_HOSTS:
        return None
    found = _PULL_PATH_RE.match(parts.path)
    return (found.group(1), int(found.group(2))) if found else None


class _PrRefs(HTMLParser):
    """PR numbers in the doc's text and pull links, outside script, style and its <footer>. Text in code is left out:
    a run or step number quoted as the product shows it (#16) is not a PR. Text runs on across inline tags, so
    acme/app<b>#7</b> reads as one ref."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[tuple[str, int]] = []
        """Each PR named: its owner/repo, empty for a bare #N, and its number."""
        self._hidden = 0
        self._footer = 0
        self._quoted = 0
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _RUN_ON_TAGS:
            self._end_text()
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag == "footer":
            self._footer += 1
        elif tag in _QUOTED_TAGS:
            self._quoted += 1
        elif (
            tag == "a"
            and not self._hidden
            and not self._footer
            and (pr := map_link_to_pr(dict(attrs).get("href") or ""))
        ):
            self.refs.append(pr)

    def handle_endtag(self, tag: str) -> None:
        if tag not in _RUN_ON_TAGS:
            self._end_text()
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif tag == "footer":
            self._footer = max(0, self._footer - 1)
        elif tag in _QUOTED_TAGS:
            self._quoted = max(0, self._quoted - 1)

    def handle_data(self, data: str) -> None:
        if not self._hidden and not self._footer and not self._quoted:
            self._text.append(data)

    def close(self) -> None:
        super().close()
        self._end_text()

    def _end_text(self) -> None:
        self.refs.extend((repo, int(n)) for repo, n in _PR_NUMBER_RE.findall("".join(self._text)))
        self._text = []


def find_other_pr_problems(page: str, number: int, repo: str = "") -> list[str]:
    """A review doc names only its own PR: the PRs it was built from or that come after it are noise to the owner
    reading this one, so they go in one footer line at the bottom, and the text says what each is in words. A bare #N
    is in the doc's own repo; with `repo` empty, a qualified ref with the doc's number counts as its own."""
    refs = _PrRefs()
    try:
        refs.feed(page)
        refs.close()
    except (AssertionError, ValueError):
        return []  # the outline check already refuses markup that cannot be read
    own = repo.lower()
    others = sorted(
        {
            f"{named}#{n}" if named else f"#{n}"
            for named, n in refs.refs
            if n != number or (own and named and named.lower() != own)
        }
    )
    if not others:
        return []
    listed = ", ".join(others[:6]) + (", …" if len(others) > 6 else "")
    return [
        f"it names other PRs outside its footer ({listed}); a review doc names only its own PR #{number}: say what "
        "each is in words (the verify stage, a later PR) and put the numbers in one <footer> line at the bottom "
        "(Built on: …); a number that is not a PR (a run, as the product shows it) goes in <code>"
    ]


@dataclass
class DocBody:
    """The first screen's paragraphs, each fold summary, and the text of each h2 section, folds included."""

    has_verdict_strip: bool = False
    intro: list[str] = field(default_factory=list[str])
    """The paragraphs before the first h2, outside closed folds."""
    sections: dict[str, str] = field(default_factory=dict[str, str])
    summaries: list[str] = field(default_factory=list[str])


class _BodyReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.body = DocBody()
        self._unread = 0
        self._details: list[list[bool]] = []
        self._heading: list[str] | None = None
        self._section: list[str] | None = None
        self._section_name = ""
        self._summary: list[str] | None = None
        self._intro: list[str] | None = None

    def _folded(self) -> bool:
        return any(not opened and not in_summary for opened, in_summary in self._details)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BODY_UNREAD_TAGS:
            self._unread += 1
            return
        if self._unread:
            return
        if tag not in _INLINE_TAGS:
            self._space()
        if tag == "h2" and not self._folded():
            self._end_heading()
            self._end_section()
            self._end_intro()
            self._heading = []
        elif tag == "details":
            self._details.append(["open" in dict(attrs), False])
        elif tag == "summary" and self._details:
            self._details[-1][1] = True
            self._summary = []
        elif tag == "dl" and "verdict" in (dict(attrs).get("class") or "").split():
            self.body.has_verdict_strip = True
        elif tag == "p" and self._section is None and self._heading is None and not self._folded():
            self._end_intro()
            self._intro = []

    def handle_endtag(self, tag: str) -> None:
        if tag in _BODY_UNREAD_TAGS:
            self._unread = max(0, self._unread - 1)
            return
        if self._unread:
            return
        if tag not in _INLINE_TAGS:
            self._space()
        if tag == "h2":
            self._end_heading()
        elif tag == "p":
            self._end_intro()
        elif tag == "summary" and self._details:
            self._details[-1][1] = False
            if self._summary is not None:
                self.body.summaries.append(" ".join("".join(self._summary).split()))
                self._summary = None
        elif tag == "details" and self._details:
            self._details.pop()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._unread and tag not in _INLINE_TAGS:
            self._space()

    def handle_data(self, data: str) -> None:
        if self._unread:
            return
        for part in (self._heading, self._section, self._summary, self._intro):
            if part is not None:
                part.append(data)

    def close(self) -> None:
        super().close()
        self._end_heading()
        self._end_section()
        self._end_intro()

    def _space(self) -> None:
        self.handle_data(" ")

    def _end_heading(self) -> None:
        if self._heading is not None:
            self._section_name = " ".join("".join(self._heading).split())
            self._section, self._heading = [], None

    def _end_section(self) -> None:
        if self._section is not None:
            self.body.sections.setdefault(self._section_name, " ".join("".join(self._section).split()))
        self._section = None

    def _end_intro(self) -> None:
        if self._intro is not None:
            self.body.intro.append(" ".join("".join(self._intro).split()))
            self._intro = None


def read_doc_body(page: str) -> DocBody:
    reader = _BodyReader()
    try:
        reader.feed(page)
        reader.close()
    except (AssertionError, ValueError):
        pass
    return reader.body


def find_first_screen_problems(body: DocBody, best_place_lines: list[str]) -> list[str]:
    """Before the first h2, paragraphs that start with the four labels in order, in at most 170 words. A You decide
    paragraph is optional: after After, before Size and risk."""
    positions = {
        label: next((index for index, paragraph in enumerate(body.intro) if paragraph.startswith(label)), None)
        for label in (*FIRST_SCREEN_LABELS, DECIDE_LABEL)
    }
    decide = positions.pop(DECIDE_LABEL)
    missing = [label for label, index in positions.items() if index is None]
    if missing:
        return [
            f"the first screen, the paragraphs before the first h2, has no paragraph that starts with "
            f"{', '.join(missing)}; it has one each of {', '.join(FIRST_SCREEN_LABELS)} in that order"
        ]
    found = [index for index in positions.values() if index is not None]
    after, size = positions["After:"], positions["Size and risk:"]
    if found != sorted(found) or (decide is not None and not (after < decide < size)):  # type: ignore[operator]
        return [
            f"the first screen has its labels out of order; the order is {', '.join(FIRST_SCREEN_LABELS)}, with "
            f"{DECIDE_LABEL} only when there is a question, between After: and Size and risk:"
        ]
    words = sum(count_words(paragraph) for paragraph in body.intro)
    words -= sum(count_words(line) for line in best_place_lines if any(line in p for p in body.intro))
    if words > FIRST_SCREEN_MAX_WORDS:
        return [
            f"the first screen has {words} words in its paragraphs, over {FIRST_SCREEN_MAX_WORDS}; keep each label's "
            "point and move the rest below a fold"
        ]
    return []


_FILLER_RE = re.compile(
    r"^\W*(?:nothing to decide\b"
    r"|(?:none|n/a|nothing here|no changes|not applicable)\b(?=\s*(?:[.:;,!\u2014\u2013-]|$)))",
    re.I,
)
_FILLER_LABEL_RE = re.compile(
    "^(?:" + "|".join(re.escape(label) for label in (*FIRST_SCREEN_LABELS, DECIDE_LABEL)) + r")\s*"
)


def find_filler_problems(body: DocBody) -> list[str]:
    """A first-screen paragraph or an h2 section that opens with 'Nothing to decide', 'None' and the like says
    nothing: the label or section is left out, or the line says what to check."""
    problems: list[str] = []
    for paragraph in body.intro:
        label = _FILLER_LABEL_RE.match(paragraph)
        if label and _FILLER_RE.match(paragraph[label.end() :]):
            problems.append(
                f"the first screen line '{_shorten(paragraph)}' is filler; leave the line out, or for You decide: "
                "write only the thing to check"
            )
    for name, text in body.sections.items():
        if _FILLER_RE.match(text):
            problems.append(f"the section '{name}' says '{_shorten(text)}'; a section with nothing to say is left out")
    return problems


_SHELL_COMMAND_RE = re.compile(
    r"^\s*(?:\$\s*)?(?:\./|(?:curl|python3?|uv|pip|npm|npx|pnpm|yarn|node|pytest|bash|sh|make|docker|kubectl|helm|gh|git"
    r"|psql|aws|ssh|bridge|guild)(?:\s|$))"
)
_PASSWORD_RE = re.compile(
    r"(?<!\ba )(?<!\bthe )(?<!\bno )(?<!\bany )password\s*[:=]\s*(?!&lt;|<|\u2026|\.\.\.|\$|\{)[\w!@#%^*+\"'-]", re.I
)
_TAG_RE = re.compile(r"<[^>]*>")
_LOGINS_MARKER = "sandbox-logins"
MAX_VISIBLE_BREAK_BULLETS = 3
MAX_CHECKS_ITEMS = 6
_HOW_TO_TEST_HEAD_RE = re.compile(r"^[\W\d]*how to test\b", re.I)
_HOW_IT_WORKS = "How it works"
_HOW_IT_WORKS_RE = re.compile(r"^[\W\d]*how it works\b", re.I)


class _SectionRuleReader(HTMLParser):
    """Visible bullets in What else could break, pre blocks and shell-command code in How to test, and the list items,
    h3s and folds in Checks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.break_bullets = 0
        self.checks_items = 0
        self._lists = 0
        self.checks_visible_items = 0
        self.checks_h3 = 0
        self.checks_folds = 0
        self.checks_in_fold = False
        self.checks_seen = False
        self._fold_heading: list[str] | None = None
        self.test_pre = 0
        self.test_commands: list[str] = []
        self._section = ""
        self._details = 0
        self._heading: list[str] | None = None
        self._code: list[str] | None = None
        self._unread = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._unread += 1
        if self._unread:
            return
        in_checks = bool(_OWN_CHECKS_RE.match(self._section))
        if tag == "details":
            self._details += 1
            self.checks_folds += in_checks and not self.checks_visible_items
        elif tag == "h2" and not self._details:
            self._heading = []
        elif tag == "h2":
            self._fold_heading = []
        elif tag == "h3" and in_checks:
            self.checks_h3 += 1
        elif tag in ("ul", "ol"):
            self._lists += 1
        elif tag == "li" and in_checks:
            self.checks_items += self._lists <= 1
            self.checks_visible_items += not self._details
        elif tag == "li" and not self._details and _CLOSE_BREAK_RE.match(self._section):
            self.break_bullets += 1
        elif tag == "pre" and _HOW_TO_TEST_HEAD_RE.match(self._section):
            self.test_pre += 1
        elif tag == "code" and _HOW_TO_TEST_HEAD_RE.match(self._section):
            self._code = []

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._unread = max(0, self._unread - 1)
            return
        if self._unread:
            return
        if tag == "details":
            self._details = max(0, self._details - 1)
        elif tag in ("ul", "ol"):
            self._lists = max(0, self._lists - 1)
        elif tag == "h2" and self._heading is not None:
            self._section = " ".join("".join(self._heading).split())
            self.checks_seen |= bool(_OWN_CHECKS_RE.match(self._section))
            self._heading = None
        elif tag == "h2" and self._fold_heading is not None:
            self.checks_in_fold |= bool(_OWN_CHECKS_RE.match(" ".join("".join(self._fold_heading).split())))
            self._fold_heading = None
        elif tag == "code" and self._code is not None:
            text = " ".join("".join(self._code).split())
            if _SHELL_COMMAND_RE.match(text):
                self.test_commands.append(text)
            self._code = None

    def handle_data(self, data: str) -> None:
        if self._unread:
            return
        if self._heading is not None:
            self._heading.append(data)
        if self._fold_heading is not None:
            self._fold_heading.append(data)
        if self._code is not None:
            self._code.append(data)


def find_section_rule_problems(page: str) -> list[str]:
    reader = _SectionRuleReader()
    try:
        reader.feed(page)
        reader.close()
    except (AssertionError, ValueError):
        pass
    problems: list[str] = []
    if reader.break_bullets > MAX_VISIBLE_BREAK_BULLETS:
        problems.append(
            f"{_CLOSE_BREAK} has {reader.break_bullets} visible bullets, over {MAX_VISIBLE_BREAK_BULLETS}; keep the "
            "three that a user would notice, each one short, and move callers, readers, versions and Reuse into one "
            "fold under it"
        )
    if reader.test_pre:
        problems.append(
            "How to test has a code block; it holds only what a person does and sees in the product UI: move "
            "commands to Checks"
        )
    for command in reader.test_commands[:3]:
        problems.append(
            f"How to test has the command '{_shorten(command, 6)}'; it holds only what a person does and sees in the "
            "product UI: move commands to Checks"
        )
    if reader.checks_in_fold or reader.checks_folds:
        problems.append(f"{CHECKS} is inside a <details> fold; make it a visible h2 with one short list")
    elif reader.checks_seen and not reader.checks_visible_items:
        problems.append(f"{CHECKS} has no visible list; one short list of what passed, ran live and is missing")
    if reader.checks_h3:
        problems.append(
            f"{CHECKS} has {reader.checks_h3} h3 part(s); it is one list, with no Tests, Reviews or Verified parts"
        )
    if reader.checks_items > MAX_CHECKS_ITEMS:
        problems.append(
            f"{CHECKS} has {reader.checks_items} list items, over {MAX_CHECKS_ITEMS}; keep the key facts: what "
            "passed, what ran live, what is still missing"
        )
    return problems


def find_password_problems(page: str) -> list[str]:
    """The sandbox card on the dashboard holds the logins; a doc names the card and never a password."""
    if _LOGINS_MARKER in page or _PASSWORD_RE.search(_TAG_RE.sub("", page)):
        return [
            "the HTML has a password or the sandbox-logins marker; link the dashboard's sandbox card "
            "(/reviews/<owner>/<repo>/<n>/sandbox) and remove the login"
        ]
    return []


def find_top_problems(body: DocBody) -> list[str]:
    """The line counts sit in the first screen's Size and risk paragraph; a verdict strip has no place there."""
    problems: list[str] = []
    if body.has_verdict_strip:
        problems.append(
            'it has a verdict strip (<dl class="verdict">); remove it: the first screen is the labelled paragraphs'
        )
    if not any(_LINES_CHANGED_RE.search(paragraph) for paragraph in body.intro):
        problems.append(
            f"its first screen has no '{_LINES_CHANGED}' in the Size and risk paragraph, with the two counts as numbers"
        )
    return problems


_REPLACED_SECTION_RE = re.compile(r"\s*(?:in short|user story)\b", re.IGNORECASE)


def list_best_place_lines(page: str) -> list[str]:
    """The lines shown outside folds that start with the label and go on with a sentence; what it says is not judged."""
    found: list[str] = []
    for text in "".join(_read_visible(page).text).split(_LINE_END):
        line = " ".join(text.split())
        if not line.casefold().startswith(BEST_PLACE_LABEL.casefold()):
            continue
        sentence = line[len(BEST_PLACE_LABEL) :].strip()
        if count_words(sentence) >= BEST_PLACE_MIN_WORDS and not _FILLER_RE.match(sentence):
            found.append(line)
    return found


def find_section_problems(headings: list[str]) -> list[str]:
    """Every doc has What else could break, Where to look and Checks; a How it works comes first, right after the first
    screen."""
    problems: list[str] = []
    for text in headings:
        if _REPLACED_SECTION_RE.match(text):
            problems.append(f"'{text}' is replaced by the first screen: For, Problem today, After, Size and risk")
    how = next((i for i, text in enumerate(headings) if _HOW_IT_WORKS_RE.match(text)), None)
    if how:
        problems.append(
            f"'{_HOW_IT_WORKS}' is not the first h2; it comes right after the first screen, before "
            f"'{headings[0]}', with the before and after diagram"
        )
    if not any(_CLOSE_BREAK_RE.match(text) for text in headings):
        problems.append(f"it has no '{_CLOSE_BREAK}' h2: each other caller, reader or version the change touches")
    if not any(_WHERE_TO_LOOK_RE.match(text) for text in headings):
        problems.append("it has no 'Where to look' h2: the files in reading order, each with what to check there")
    if not any(_OWN_CHECKS_RE.match(text) for text in headings):
        problems.append(f"it has no '{CHECKS}' h2: one short visible list of what passed, ran live and is missing")
    return problems


_ASKS_RE = re.compile(r"\?(?=\W*(?:\s|$))|\bmy pick\b|\bI (?:recommend|would)\b", re.I)
_QUESTIONS_FOLLOW_RE = re.compile(r"\bquestions?\b.{0,40}\bat the end\b", re.I)
_QUESTIONS_HEAD_RE = re.compile(r"^[\W\d]*questions? for you\b", re.I)


def find_question_problems(page: str, body: DocBody, headings: list[str]) -> list[str]:
    """The first screen only says that questions follow; they stand at the end, after the context they need."""
    decide = next((paragraph for paragraph in body.intro if paragraph.startswith(DECIDE_LABEL)), "")
    announced = bool(_QUESTIONS_FOLLOW_RE.search(decide))
    shape = (
        f"the first screen says only '{DECIDE_LABEL} one question, at the end of this page.', and a visible "
        f"'{QUESTIONS}' h2 ends the doc: each question with its context, picture, options and your pick"
    )
    if _ASKS_RE.search(decide):
        return [f"the first screen asks '{_shorten(decide)}' before the reader has the context; {shape}"]
    at = next((index for index, text in enumerate(headings) if _QUESTIONS_HEAD_RE.match(text)), None)
    if at is None:
        return (
            [f"the first screen says that questions follow, and the doc has no '{QUESTIONS}' h2"] if announced else []
        )
    problems: list[str] = []
    if not announced:
        problems.append(f"it has '{headings[at]}' and the first screen does not say so; {shape}")
    section = _read_visible_section(page, _QUESTIONS_HEAD_RE)
    if section is None:
        problems.append(f"'{headings[at]}' is hidden or in a fold; it stays visible")
    elif not "".join(section.text).strip():
        problems.append(f"'{headings[at]}' shows no question; each one stands there, visible")
    after = [text for text in headings[at + 1 :] if not _CHANGES_SINCE_RE.search(text)]
    if after:
        problems.append(f"'{after[0]}' comes after '{headings[at]}', which ends the doc")
    return problems


def find_layer_problems(body: DocBody) -> list[str]:
    ids = [match.group(0).strip() for summary in body.summaries if (match := _SUMMARY_ID_RE.match(summary))]
    if not ids:
        return []
    return [
        f"{len(ids)} fold summaries start with an id ({', '.join(ids[:4])}{', …' if len(ids) > 4 else ''}); start "
        "each with its point, the id after it if kept"
    ]


def split_into_sentences(block: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(block):
        if _ABBREVIATION_END_RE.search(block[start : match.start()]):
            continue
        sentences.append(block[start : match.start()].strip())
        start = match.end()
    sentences.append(block[start:].strip())
    return [sentence for sentence in sentences if sentence]


def count_words(text: str) -> int:
    return len(_WORD_RE.findall(text))


def _shorten(text: str, words: int = 14) -> str:
    parts = text.split()
    return " ".join(parts[:words]) + (" …" if len(parts) > words else "")


_QUOTE_RE = re.compile(r"[\"\u201c\u201d\u00ab\u00bb]")
_OWNER_WORDS_RE = re.compile(r"Q#\d+")
_PRODUCT_LINE_RE = re.compile(r"^\W*product decisions?\b\W*(?P<rest>.*)$", re.I)
_NONE_RE = re.compile(r"^\W*(?:none|no\b|nothing|n/a)", re.I)
_OWNER_SOURCE_RE = re.compile(r"\b(?:Q|A)#\d+|\bask\s*#\d+|\b(?:message|msg)s?\s*#\d+|\bbridge show \d+", re.I)
# "asks" is left out: "the owner's asks" names a request, not words put in their mouth.
_ATTRIBUTION_VERBS = (
    r"(?:\b(?:decided|decides|approved|approves|asked|said|says|wants|wanted|requested)\b"
    r"|(?:решил|одобрил|просил|сказал|хочет|хотел)\w*)"
)
# Only nouns that name words already given: "OK", "go", "call" and "approval" mostly name one still awaited ("needs
# Sam's OK"), and "order" also means a sequence ("in Sam's order").
_OWNER_WORD_NOUNS = r"(?:answers?|decisions?|examples?|instructions?|picks?|repl(?:y|ies)|rules?|words)\b"
# A negation or a condition makes a sentence too unclear to check: it may say something is still pending. In a
# state claim it counts anywhere; in words put in the owner's mouth, only before the verb ("decided that ... will").
HEDGE_RE = re.compile(
    r"\b(?:not|never|no longer|once|if|when|until|after|before|unless|will|yet to|не|если|когда|пока|после|до)\b|n't",
    re.I,
)
_AUXILIARY = r"(?:has|have|had|did|does|already|also|just|уже)"
# A wrapped line goes on its sentence; a blank line or a list item starts a new one.
_WRAP_RE = re.compile(r"\n(?![ \t]*(?:\n|[-*\u2022]\s|\d+[.)]\s))")


def split_sentences(text: str) -> list[str]:
    return [s for line in _WRAP_RE.sub(" ", text).splitlines() for s in _SENTENCE_END_RE.split(line)]


def find_unsourced_owner_words(text: str, owner_names: "list[str]") -> list[str]:
    """Each sentence that says the owner decided, approved, asked, said or wants something, with the owner as who
    did it ("Sam approved", "approved by Sam", "Sam's answer"), and no source: neither the Q#N of their answer, a
    message's id nor their words in quotes. Any quote mark counts, as for decided blocks. A request to the owner ("I
    asked Sam"), a negation or a condition before the verb ("Once Sam approves", "not yet approved by Sam") and a
    question pass."""
    names = [n for n in dict.fromkeys(n.strip() for n in owner_names) if n]
    if not names:
        return []
    owner = "(?<!\\w)(?:" + "|".join(re.escape(n) for n in names) + ")(?!\\w)"
    said_re = re.compile(
        rf"{owner}(?:\s+{_AUXILIARY})*\s+{_ATTRIBUTION_VERBS}|{_ATTRIBUTION_VERBS}\s+by\s+{owner}"
        rf"|{owner}['\u2019]s\s+{_OWNER_WORD_NOUNS}",
        re.I,
    )
    return [
        " ".join(sentence.split())
        for sentence in split_sentences(text)
        if (said := said_re.search(sentence))
        and not sentence.rstrip().endswith("?")
        and not HEDGE_RE.search(sentence[: said.end()])
        and not (_OWNER_WORDS_RE.search(sentence) or _OWNER_SOURCE_RE.search(sentence) or _QUOTE_RE.search(sentence))
    ]


def map_owner_words_to_refusal(sentences: "list[str]", owner: str) -> str:
    return (
        f"bridge: '{_shorten(sentences[0])}' puts words in {owner}'s mouth with no source. A sentence saying {owner} "
        f"decided, approved, asked, said or wants something, or naming {owner}'s answer, decision or rule, carries the "
        f"Q#N of the answer, the message it came in (message #N), or {owner}'s words in quotes; or say it as your own "
        "call."
    )


class _DecidedBlocks(HTMLParser):
    """Each folded block with a decided mark, as its summary and whether it carries the owner's words (a Q#N, a
    quotation) or a technical mark."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.unbacked: list[str] = []
        self._open: list[dict[str, object]] = []
        self._spans: list[bool] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        if self._hidden:
            return
        if tag == "details":
            self._open.append({"summary": [], "in_summary": False, "decided": False, "backed": False})
        elif tag == "summary" and self._open:
            self._open[-1]["in_summary"] = True
        elif tag in ("blockquote", "q"):
            self._back()
        if tag == "span":
            classes = (dict(attrs).get("class") or "").split()
            self._spans.append("mark" in classes)
            if "mark" in classes and self._open:
                if "decided" in classes:
                    self._open[-1]["decided"] = True
                if "technical" in classes:
                    self._back()

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
            return
        if self._hidden:
            return
        if tag == "summary" and self._open:
            self._open[-1]["in_summary"] = False
        elif tag == "span" and self._spans:
            self._spans.pop()
        elif tag == "details" and self._open:
            block = self._open.pop()
            if block["decided"] and not block["backed"]:
                self.unbacked.append(" ".join("".join(block["summary"]).split()))  # type: ignore[arg-type]

    def handle_data(self, data: str) -> None:
        if self._hidden or not self._open:
            return
        if self._open[-1]["in_summary"] and not any(self._spans):
            self._open[-1]["summary"].append(data)  # type: ignore[union-attr]
        if _OWNER_WORDS_RE.search(data) or _QUOTE_RE.search(data):
            self._back()

    def _back(self) -> None:
        for block in self._open:
            block["backed"] = True


def find_decision_problems(page: str, blocks: "list[_Block]", owner: str) -> list[str]:
    """A decided mark or a Product decisions line says the owner decided: it carries their words (in quotes) or the
    Q#N of their answer. A technical decision the author made is marked `technical` as well."""
    reader = _DecidedBlocks()
    try:
        reader.feed(page)
        reader.close()
    except (AssertionError, ValueError):
        pass
    problems = [
        f"the decided block '{_shorten(summary)}' has no Q#N and no quoted words of {owner}: a product decision "
        f"(what a user, an admin or an operator does or sees) is decided only on {owner}'s words; "
        "add them, or if it is a technical choice you made yourself add the mark technical"
        for summary in reader.unbacked
    ]
    for block in blocks:
        line = _PRODUCT_LINE_RE.match(" ".join("".join(block.text).split()))
        if (
            line
            and not _NONE_RE.match(line["rest"])
            and not (_OWNER_WORDS_RE.search(line["rest"]) or _QUOTE_RE.search(line["rest"]))
        ):
            problems.append(
                f"the Product decisions line '{_shorten(line['rest'])}' has no Q#N and no quoted words of {owner}"
            )
    return problems


_UI_NOISE_RE = re.compile(r"\.stories\.\w+$|\.snap$|(?:^|/)__snapshots__/")
_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|e2e|__snapshots__)/|(?:^|/)test_[^/]*$|[._]tests?\.\w+$|\.spec\.\w+$"
)
# Test fixtures and type declarations change no screen, so they need no screenshot.
_NO_SCREEN_PATH_RE = re.compile(r"(?:^|/)(?:__fixtures__|fixtures|types)/|\.d\.ts$")


RASTER_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")


_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)


_BLOCK_BREAK = "\n\n"


class _VisibleImages(HTMLParser):
    """The src of every <img>, the href of every <a> and the text the doc shows when it opens: outside any <details>
    that is closed, outside an element with the `hidden` attribute, and outside script, style, template and textarea,
    which render nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.srcs: list[str] = []
        self.hrefs: list[str] = []
        self.text: list[str] = []
        self.text_with_folds: list[str] = []
        self._details: list[bool] = []
        self._hidden = 0
        self._hidden_el: tuple[str, int] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if self._hidden_el:
            if tag == self._hidden_el[0]:
                self._hidden_el = (tag, self._hidden_el[1] + 1)
            return
        if _is_block(tag):
            self.text_with_folds.append(_BLOCK_BREAK)
        if (_is_block(tag) or tag == "br") and all(self._details):
            self.text.append(_LINE_END)
        if "hidden" in values and tag not in _VOID_TAGS:
            self._hidden_el = (tag, 1)
        elif tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag == "details":
            self._details.append("open" in values)
        elif tag == "img" and all(self._details) and values.get("src"):
            self.srcs.append(str(values["src"]))
        elif tag == "a" and all(self._details) and not self._hidden and values.get("href"):
            self.hrefs.append(str(values["href"]))

    def handle_data(self, data: str) -> None:
        if not self._hidden and not self._hidden_el:
            self.text_with_folds.append(data)
            if all(self._details):
                self.text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_el:
            if tag == self._hidden_el[0]:
                depth = self._hidden_el[1] - 1
                self._hidden_el = (tag, depth) if depth else None
            return
        if _is_block(tag):
            self.text_with_folds.append(_BLOCK_BREAK)
            if all(self._details):
                self.text.append(_LINE_END)
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif tag == "details" and self._details:
            self._details.pop()


def _read_visible(page: str) -> _VisibleImages:
    reader = _VisibleImages()
    try:
        reader.feed(page)
        reader.close()
    except (AssertionError, ValueError):
        pass
    return reader


def read_visible_image_names(page: str) -> set[str]:
    return set(_read_visible(page).srcs)


SANDBOX_MIN_UI_LINES = 100
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>)]+")


def find_sandbox_urls(page: str) -> list[str]:
    """The http(s) URLs the doc shows when it opens (a link's href as written, or a URL written out in the text) whose
    host has a label that is exactly `sandbox` (pr-<n>.sandbox.<domain>) and no user@ part, which would open another
    host."""
    shown = _read_visible(page)
    written = [url.rstrip(".,;:") for url in _URL_IN_TEXT_RE.findall(" ".join(shown.text))]
    found: list[str] = []
    for url in [*shown.hrefs, *written]:
        try:
            parts = urlsplit(url.strip())
            host = parts.hostname or ""
        except ValueError:
            continue
        if parts.scheme in ("http", "https") and "@" not in parts.netloc and "sandbox" in host.lower().split("."):
            found.append(url)
    return found


DOC_MAX_BYTES = 20_000_000
REVIEW_LOCKFILES = ("uv.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock")

_DOC_IMAGE_SRC_RE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']([\w][\w.-]*)["']""", re.I)
_DOC_IMAGE_LINK_RE = re.compile(r"""<a\b[^>]*?\bhref\s*=\s*["']([\w][\w.-]*)["']""", re.I)


_DOC_IMAGE_PATH_RE = re.compile(r"""<(?:img\b[^>]*?\bsrc|a\b[^>]*?\bhref)\s*=\s*["']([^"'#?]+)["']""", re.I)


def find_image_folder_problems(text: str, doc_name: str) -> list[str]:
    """Images the doc names by a relative path with a folder in it: only files beside the doc are stored and served."""
    paths = [
        path
        for path in dict.fromkeys(_DOC_IMAGE_PATH_RE.findall(text))
        if "/" in path
        and not re.match(r"[a-z][a-z0-9+.-]*:|/", path, re.I)
        and Path(path).suffix.lower() in DOC_IMAGE_TYPES
    ]
    if not paths:
        return []
    return [
        "these images are named by a path in a folder, and only files beside the doc are served, so the page would "
        f"show none of them: {', '.join(paths[:5])}; save them beside {doc_name}"
    ]


def list_doc_image_names(text: str, links: bool = False) -> list[str]:
    """Image files the doc names by a bare file name: shown by <img src>, and with links also opened by <a href>."""
    names = _DOC_IMAGE_SRC_RE.findall(text) + (_DOC_IMAGE_LINK_RE.findall(text) if links else [])
    return [name for name in dict.fromkeys(names) if Path(name).suffix.lower() in DOC_IMAGE_TYPES]


def list_doc_images(text: str, source_dir: Path, links: bool = False) -> list[str]:
    """The image files the doc names by a bare file name that exist beside its source."""
    found: list[str] = []
    for name in list_doc_image_names(text, links):
        origin = source_dir / name
        listed = Path(name).suffix.lower() in DOC_IMAGE_TYPES and origin.is_file() and not origin.is_symlink()
        if listed and 0 < origin.stat().st_size <= DOC_MAX_BYTES:
            found.append(name)
    return found


_DATA_IMAGE_RE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']data:""", re.I)


def find_data_image_problems(page: str) -> list[str]:
    """Registration refuses a data: image when the PR changes UI code (find_screenshot_problems). Where the checker
    cannot tell whether it does, a data: image is refused here so the miss shows before registering."""
    if not _DATA_IMAGE_RE.search(page):
        return []
    return [
        "the doc embeds an image as a data: URL; guild review doc refuses it when the PR changes UI code: save the "
        'image as a png, jpg or webp file beside the doc and show it with <img src="name.png">'
    ]


class _EmbeddedVideo(HTMLParser):
    """Only a data: source plays: the page serves the images stored beside a doc, never a video file."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_video = False
        self.found = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "video":
            self._in_video = True
        if tag == "video" or (tag == "source" and self._in_video):
            source = (dict(attrs).get("src") or "").strip().lower()
            self.found = self.found or source.startswith("data:video/")

    def handle_endtag(self, tag: str) -> None:
        if tag == "video":
            self._in_video = False


def has_embedded_video(page: str) -> bool:
    reader = _EmbeddedVideo()
    try:
        reader.feed(page)
        reader.close()
    except (AssertionError, ValueError):
        pass
    return reader.found


def list_changed_files(worktree: Path, base: str, commit: str) -> list[str] | None:
    """The files the PR changes against its base, from the review worktree's repo; None when they cannot be read."""
    if not worktree.is_dir():
        return None
    for ref in (f"origin/{base}", base):
        try:
            listed = subprocess.run(
                ["git", "-C", str(worktree), "diff", "--name-only", "-z", f"{ref}...{commit}"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=60,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        return [name.decode("utf-8", "replace") for name in listed.split(b"\0") if name]
    return None


def count_changed_lines(worktree: Path, base: str, commit: str, added_only: bool = False) -> dict[str, int] | None:
    """Added + deleted lines (or, with `added_only`, added lines) per file the PR changes against its base; None when
    they cannot be read."""
    if not worktree.is_dir():
        return None
    for ref in (f"origin/{base}", base):
        try:
            listed = subprocess.run(
                ["git", "-C", str(worktree), "diff", "--numstat", "-z", f"{ref}...{commit}"],
                capture_output=True,
                text=True,
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=60,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        counts: dict[str, int] = {}
        records = iter(listed.split("\0"))
        for record in records:
            added, deleted, path = record.split("\t", 2) if record else ("", "", "")
            if not path and record:
                next(records, "")
                path = next(records, "")
            if path:
                counts[path] = (
                    (int(added) + (0 if added_only else int(deleted))) if added.isdigit() and deleted.isdigit() else 0
                )
        return counts
    return None


def _is_counted_ui_file(path: str, ui_paths: tuple[str, ...]) -> bool:
    return (
        any(fnmatch.fnmatchcase(path, glob) for glob in ui_paths)
        and not _TEST_PATH_RE.search(path)
        and not _UI_NOISE_RE.search(path)
    )


def find_change_problems(
    page: str,
    images: list[str],
    worktree: Path | None,
    base: str,
    commit: str,
    ui_paths: tuple[str, ...],
    generated_files: tuple[str, ...],
    queue_files: list[str] | None = None,
    design_section: bool = False,
) -> tuple[list[str], list[str]]:
    """What registration checks against the PR's changed files in `worktree`: the screenshots and the sandbox link a
    UI change needs. `images` are the doc's image files beside it (list_doc_images). A PR under the large size gets no
    worktree, so `queue_files`, the paths the queue read from GitHub, stand in: they show a change has no UI file, but
    no line counts. Returns (problems, warnings): what git could not read leaves a warning, as no edit of the doc would
    change it."""
    changed = list_changed_files(worktree, base, commit) if worktree else None
    shots = [name for name in images if Path(name).suffix.lower() in RASTER_SUFFIXES]
    counts = count_changed_lines(worktree, base, commit) if worktree and ui_paths else None
    if changed is None and queue_files:
        changed = queue_files
        if not any(_is_counted_ui_file(path, ui_paths) for path in queue_files):
            counts = {}
    added = count_changed_lines(worktree, base, commit, added_only=True) if worktree and counts else None
    if added is not None and not any(count for path, count in added.items() if _is_counted_ui_file(path, ui_paths)):
        # Only removed UI lines, such as an unused client dropped: no new screen to show or open.
        return [], []
    found = find_screenshot_problems(page, changed, ui_paths, shots)
    found += find_sandbox_problems(page, counts, ui_paths, (*REVIEW_LOCKFILES, *generated_files))
    if design_section:
        found += find_design_problems(page, changed, ui_paths, shots)
    unread = (_UNREAD_FILES, _UNREAD_LINE_COUNTS)
    return [p for p in found if p not in unread], [p for p in found if p in unread]


def read_install_config() -> dict[str, object] | str:
    """The config file registration reads (its path as bridge.config.config_path gives it); otherwise why it cannot be
    read here."""
    folder = Path(os.environ.get("GUILD_HOME") or Path.home() / ".config/bridge")
    path = Path(os.environ.get("BRIDGE_CONFIG") or folder / "config.toml")
    if not path.is_file():
        return "no guild config file here"
    try:
        import tomllib  # Python 3.11+; hosts may run an older python3, which still runs every other check
    except ImportError:
        return "reading guild's config needs Python 3.11 or newer"
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return f"guild's config cannot be read: {exc}"


def read_install_ui_settings(raw: dict[str, object] | str) -> tuple[tuple[str, ...], tuple[str, ...]] | str:
    """The install's review_ui_paths and review_generated_files, each a list of non-empty strings as bridge.config
    requires; otherwise why they cannot be read here."""
    if isinstance(raw, str):
        return raw
    settings: list[tuple[str, ...]] = []
    for key in ("review_ui_paths", "review_generated_files"):
        value: object = raw.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in cast(list[object], value)):
            return f"{key} in guild's config is not a list of non-empty strings"
        settings.append(tuple(cast(list[str], value)))
    return settings[0], settings[1]


_UNREAD_LINE_COUNTS = (
    "the PR's changed line counts cannot be read, so the sandbox link a big UI change needs was not checked"
)
_UNREAD_FILES = "the PR's changed files cannot be read, so the screenshots a UI change needs were not checked"


def find_sandbox_problems(
    page: str,
    line_counts: dict[str, int] | None,
    ui_paths: tuple[str, ...],
    skipped: tuple[str, ...],
) -> list[str]:
    """A PR with SANDBOX_MIN_UI_LINES or more changed lines in UI files (tests, stories, snapshots and `skipped` base
    names left out) shows a sandbox link (find_sandbox_urls) outside any closed <details>; the sandbox lane makes
    those links and the owner opens them, so they are not fetched here. `line_counts` is added + deleted per changed
    file; None when they cannot be read: it comes from a separate git call than the file names."""
    if not ui_paths:
        return []
    if line_counts is None:
        return [_UNREAD_LINE_COUNTS]
    lines = sum(
        count
        for path, count in line_counts.items()
        if any(fnmatch.fnmatchcase(path, glob) for glob in ui_paths)
        and not _TEST_PATH_RE.search(path)
        and not _UI_NOISE_RE.search(path)
        and not any(fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], name) for name in skipped)
    )
    if lines < SANDBOX_MIN_UI_LINES:
        return []
    if not find_sandbox_urls(page):
        return [
            f"the PR changes {lines} UI lines and the doc has no sandbox link outside a closed <details> (a "
            "pr-<number>.sandbox.<domain> address): the owner's rule is that a medium or large UI change needs a "
            "sandbox he can open, so put its URL in the doc"
        ]
    return []


MIN_VISIBLE_SCREENSHOTS = 2


def find_screenshot_problems(
    page: str, changed: list[str] | None, ui_paths: tuple[str, ...], shots: list[str]
) -> list[str]:
    """A PR that changes UI code (a file under a configured glob that is not a test) ships a doc with a screenshot: a
    raster image (`shots`, the doc's png/jpg/jpeg/webp files that exist beside it), at least two of them visible: the
    screen before and after. `changed` is the PR's changed
    files; None or empty when they cannot be read."""
    if not ui_paths:
        return []
    if not changed:
        return [_UNREAD_FILES]
    ui = [
        path
        for path in changed
        if not _TEST_PATH_RE.search(path)
        and not _NO_SCREEN_PATH_RE.search(path)
        and any(fnmatch.fnmatchcase(path, glob) for glob in ui_paths)
    ]
    if not ui:
        return []
    changes = f"the PR changes UI code ({ui[0]}{f' and {len(ui) - 1} more' if len(ui) > 1 else ''})"
    visible = set(shots) & read_visible_image_names(page)
    if len(visible) >= MIN_VISIBLE_SCREENSHOTS:
        return []
    if shots:
        return [
            f"{changes} and the doc has {len(visible)} visible screenshot(s): it needs two outside any closed "
            "<details>, how the screen looked before and after, right under the first screen"
        ]
    return [
        f"{changes} but the doc has no screenshot: it needs two, how the screen looked before and after, right under "
        "the first screen. Take them of the changed screens on the sandbox or locally with Playwright in a hidden "
        "window, save them as png, jpg or webp files beside the doc and show them with "
        '<img src="name.png"> (an svg, a data: image or a missing file does not count)'
    ]


_VISIBLE_MARK = "\u2063"
_COMPONENT_SUFFIXES = (".tsx", ".jsx")
_SECTION_HEAD_RE = re.compile(r"<h([23])\b[^>]*>(.{0,500}?)</h\1\s*>", re.I | re.S)
_DESIGN_HEAD_RE = re.compile(
    r"^[\W\d]*(?:design\s*(?:$|[:\u00b7\u2013\u2014-])|(?:her|his|their) screens? and ours\b)", re.I
)
_NO_DESIGN_RE = re.compile(r"\bno design\s*:\s*\w", re.I)
_DIFFERENCES_RE = re.compile(r"\bdifferences?\s*[:.]\s*\w", re.I)
DESIGN_SECTION_ASK = (
    "'Design' section. List every state there (closed, opened, before and after each action, after a reload, empty, "
    "error): per state one <figure> with two pictures, ours and the design's, and a caption naming the state. Then "
    "'Differences:' with each difference, its reason and who agreed, or 'Differences: none seen'. Without a design, "
    "one line there: 'No design: <why>'"
)


def find_design_problems(
    page: str, changed: list[str] | None, ui_paths: tuple[str, ...], shots: list[str]
) -> list[str]:
    """A PR that changes a component file has a visible Design section: our picture of each state beside the design's,
    and their differences, or the line that says why there is no design. Whether every state is there is for the
    reader: a check cannot know them."""
    components = [
        path
        for path in changed or []
        if path.endswith(_COMPONENT_SUFFIXES)
        and not _NO_SCREEN_PATH_RE.search(path)
        and _is_counted_ui_file(path, ui_paths)
    ]
    if not components:
        return []
    section = _read_visible_section(page, _DESIGN_HEAD_RE)
    if section is None:
        return [f"the PR changes screens ({components[0]}) and the doc has no visible {DESIGN_SECTION_ASK}"]
    text = " ".join(" ".join(section.text).split())
    if _NO_DESIGN_RE.search(text):
        return []
    missing: list[str] = []
    if len(set(section.srcs) & set(shots)) < 2:
        missing.append("a visible pair of pictures, ours and the design's")
    if not _DIFFERENCES_RE.search(text):
        missing.append("a visible 'Differences:' line")
    return (
        [f"the Design section lacks {' and '.join(missing)}. The doc needs a {DESIGN_SECTION_ASK}"] if missing else []
    )


def _read_visible_section(page: str, title_re: re.Pattern[str]) -> _VisibleImages | None:
    """What shows under the first visible h2 or h3 that matches, up to the next one of its level or above."""
    page = _HTML_COMMENT_RE.sub(" ", page)
    headings = list(_SECTION_HEAD_RE.finditer(page))
    for index, heading in enumerate(headings):
        if not title_re.match(" ".join(html.unescape(_TAG_RE.sub(" ", heading.group(2))).split())):
            continue
        if not "".join(_read_visible(page[: heading.end(2)] + _VISIBLE_MARK).text).endswith(_VISIBLE_MARK):
            continue
        end = next((h.start() for h in headings[index + 1 :] if h.group(1) <= heading.group(1)), len(page))
        return _read_visible(page[heading.end() : end])
    return None


MIN_SVG_TEXT_PX = 14
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_SVG_TEXT_SELECTOR_RE = re.compile(r"(?:^|[\s>+~])(?:text|tspan)(?![\w-])", re.I)
_FONT_PX_RE = re.compile(r"(?<![\w-])font(?:-size)?\s*:\s*(?:[^;]*?\s)?(\d+(?:\.\d+)?)px", re.I)
_FONT_SIZE_ATTR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)(?:px)?\s*$")


class _SvgTextSizes(HTMLParser):
    """Every px size a doc gives its SVG text, from its own style rules and from <text> elements' attributes."""

    def __init__(self) -> None:
        super().__init__()
        self.sized: list[tuple[str, float]] = []
        self._in_style = False
        self._svg_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "svg":
            self._svg_depth += 1
        elif tag == "style":
            self._in_style = True
        elif tag in ("text", "tspan") and self._svg_depth:
            given = {name: value or "" for name, value in attrs}
            if (m := _FONT_SIZE_ATTR_RE.match(given.get("font-size", ""))) or (
                m := _FONT_PX_RE.search(given.get("style", ""))
            ):
                self.sized.append((f"<{tag}> with font-size {m.group(1)}px", float(m.group(1))))

    def handle_endtag(self, tag: str) -> None:
        if tag == "svg":
            self._svg_depth = max(0, self._svg_depth - 1)
        elif tag == "style":
            self._in_style = False

    def handle_data(self, data: str) -> None:
        if not self._in_style:
            return
        for selector, declarations in _CSS_RULE_RE.findall(data):
            parts = [p.strip() for p in selector.split(",") if _SVG_TEXT_SELECTOR_RE.search(p.strip())]
            if parts and (m := _FONT_PX_RE.search(declarations)):
                self.sized.append((f"the rule '{parts[0]}' sets {m.group(1)}px", float(m.group(1))))


def find_small_svg_text_problems(page: str) -> list[str]:
    """Diagram labels under MIN_SVG_TEXT_PX: the shared style keeps a page's own px sizes, so a doc that sets its SVG
    text small stays small however big the rest of the page is."""
    reader = _SvgTextSizes()
    reader.feed(page)
    small = list(dict.fromkeys(where for where, px in reader.sized if px < MIN_SVG_TEXT_PX))
    return [
        f"SVG text is under {MIN_SVG_TEXT_PX}px: {where}; set it to {MIN_SVG_TEXT_PX}px or more and widen the diagram"
        for where in small
    ]


_WHOLE_TAGS = frozenset({"table", "figure", "svg"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


@dataclass
class _Block:
    text: list[str] = field(default_factory=list[str])


class _BlockReader(HTMLParser):
    """The doc as blocks in reading order (paragraphs, list items, headings, summaries), except that a table, a figure
    and an inline svg are one block each with everything inside them: a caption and an image's alt text belong to
    their figure."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[_Block] = []
        self._hidden = 0
        self._whole: list[str] = []
        self._block: _Block | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
            return
        if self._hidden:
            return
        if tag in _WHOLE_TAGS:
            if not self._whole:
                self._start_block()
            self._whole.append(tag)
        elif _is_block(tag) and not self._whole:
            self._start_block()
        if tag not in _INLINE_TAGS:
            self._add(" ")
        if tag == "code":
            self._add("`")
        elif tag == "img":
            self._add(f" {dict(attrs).get('alt') or ''} ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
            return
        if self._hidden:
            return
        if tag not in _INLINE_TAGS:
            self._add(" ")
        if tag == "code":
            self._add("`")
        if tag in self._whole:
            while self._whole and self._whole.pop() != tag:
                pass
            if not self._whole:
                self._end_block()
        elif _is_block(tag) and not self._whole:
            self._end_block()

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self._add(data)

    def close(self) -> None:
        super().close()
        self._end_block()

    def _add(self, data: str) -> None:
        if self._block is None:
            self._block = _Block()
        self._block.text.append(data)

    def _start_block(self) -> None:
        self._end_block()
        self._block = _Block()

    def _end_block(self) -> None:
        if self._block is None:
            return
        if " ".join("".join(self._block.text).split()):
            self.blocks.append(self._block)
        self._block = None


def _is_block(tag: str) -> bool:
    return bool(_BLOCK_TAG_RE.fullmatch(tag)) or tag in _HEADING_TAGS


def read_blocks(page: str) -> _BlockReader:
    reader = _BlockReader()
    try:
        reader.feed(page)
        reader.close()
    except (AssertionError, ValueError):
        pass
    return reader


_NUMBER = r"(?:\d+(?:[.,]\d+)?|an?|one|two|three|four|five|six|a few|a couple of|several|half an?)"
_SPAN = rf"{_NUMBER}(?:\s*(?:[-\u2013]|to|or)\s*{_NUMBER})?"
_UNIT = r"(?:hours?|days?|weeks?|months?|sprints?)"
_PEOPLE = r"(?:engineers?|devs?|developers?|persons?|people|man|men|programmers?)"
_LABOR_RE = re.compile(
    rf"\b(?:{_SPAN}\s+)?(?:engineer|engineering|eng|person|man|dev|developer|people|staff)[- ]?{_UNIT}\b", re.I
)
"""A unit of someone's time: always a size, unless the sentence names the rule or tells what happened."""
_TIME_RE = re.compile(
    rf"\b{_SPAN}[- ]?{_UNIT}\s+(?:of\s+(?:\w+\s+)?(?:work|effort)\s+)?(?:for|per)\s+(?:{_NUMBER}|each|a single)?\s*"
    rf"(?:\w+\s+)?{_PEOPLE}\b"
    rf"|\b{_SPAN}[- ]?{_UNIT}\s+of\s+(?:dev(?:elopment)?\s+|engineering\s+|coding\s+)?(?:work|effort)\b",
    re.I,
)
"""Time for people, which is a size only when the sentence estimates work to do; else a schedule or a fact."""
_ONE = r"(?:an?|one|1|a single)"
_STAFFED_RE = re.compile(
    rf"\b{_SPAN}[- ]?{_UNIT}\s+for\s+{_ONE}\s+(?:\w+\s+)?{_PEOPLE}\b"
    rf"|\b{_ONE}\s+(?:\w+\s+)?{_PEOPLE}\s+for\s+{_SPAN}[- ]?{_UNIT}\b",
    re.I,
)
"""'5 weeks for one person', 'one engineer for two weeks': a size without any estimate word, unless it is a schedule."""
_LABELED_RE = re.compile(
    rf"\b(?:estimates?|estimated|est\.?|eta|effort|sizing|scope)\b\s*(?::|=|is|of)?\s*~?\s*{_SPAN}[- ]?{_UNIT}\b", re.I
)
"""'Estimate: 3 days': the estimate word names what the time is."""
_SPRINT_RE = re.compile(
    rf"\b(?:takes?|needs?|requires?)\s+(?:about\s+|roughly\s+)?{_SPAN}\s+sprints?\b"
    r"(?!\s+(?:planning|review|retro\w*|demo|meeting|ceremon\w+|board|goal))",
    re.I,
)
_SCHEDULE_RE = re.compile(r"\b(?:on[- ]?call|coverage|rota|rotation|shift|leave|vacation|seconded|loaned)\b", re.I)
"""Words that make a person's time a schedule, not a size of work."""
_ESTIMATE_CUE_RE = re.compile(
    r"(?:~|\b(?:estimates?|estimated|est\.|sizing|size|takes?|needs?|requires?|effort|scope|"
    r"budget|eta|roughly|about|around|approx(?:imately)?|to (?:build|implement|ship|finish|deliver|do|write|fix|port|"
    r"migrate|add|make|land))\b)",
    re.I,
)
_RULE_WORDS_RE = re.compile(r"\b(?:never|not|no|instead of|rather than|avoid|don'?t)\b[^.,;:\n]{0,25}$", re.I)
"""Words just before a match that name the rule rather than size work ('in kLOC, never engineer-days')."""
_PAST_RE = re.compile(
    r"\b(?:lost|spent|took|wasted|burned|burnt|was|were|had|did|ago|yesterday|last (?:week|month|sprint|quarter))\b",
    re.I,
)
_FUTURE_RE = re.compile(r"\b(?:will|would|'ll|going to)\b", re.I)
_CLAUSE_END_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
_PART_RE = re.compile(r"[,;]|\s(?:and|but|then)\s", re.I)
"""Where one part of a sentence ends: what happened and what will happen are told apart by their own part."""
SIZE_RULE = "the team sizes work in kLOC, never in days or weeks of someone's time"


def find_day_estimates(text: str) -> list[str]:
    """Each size of work to do written in someone's time ('3 engineer-days', 'would take 2 weeks for one person'), as
    written; not what happened ('lost 3 days of work'), a schedule ('on call 2 weeks for one engineer') or the rule
    itself ('in kLOC, never engineer-days')."""
    found: list[str] = []
    for sentence in _CLAUSE_END_RE.split(text):
        spans: list[tuple[int, int]] = []
        for pattern, needs_cue in (
            (_LABOR_RE, False), (_TIME_RE, True), (_STAFFED_RE, False), (_LABELED_RE, False), (_SPRINT_RE, False)
        ):  # fmt: skip
            if pattern is _STAFFED_RE and _SCHEDULE_RE.search(sentence):
                continue
            for match in pattern.finditer(sentence):
                if any(match.start() < end and start < match.end() for start, end in spans):
                    continue
                if _RULE_WORDS_RE.search(sentence[: match.start()]):
                    continue
                starts = [m.end() for m in _PART_RE.finditer(sentence, 0, match.start())]
                ends = [m.start() for m in _PART_RE.finditer(sentence, match.end())]
                part = sentence[(starts[-1] if starts else 0) : (ends[0] if ends else len(sentence))]
                if _PAST_RE.search(part) and not _FUTURE_RE.search(part):
                    continue
                if needs_cue and not _ESTIMATE_CUE_RE.search(sentence):
                    continue
                spans.append(match.span())
                found.append(" ".join(match.group(0).split()))
    return list(dict.fromkeys(found))


def map_estimates_to_problem(found: list[str]) -> str:
    quoted = ", ".join(f"'{estimate}'" for estimate in found[:3])
    return f"it sizes work in time ({quoted}); {SIZE_RULE}: say how many kLOC it adds or changes"


def map_row_to_path(text: str) -> str:
    """A row may point at lines (path:12-40); the file is what it names."""
    return _LINE_SUFFIX_RE.sub("", text).rstrip("/")


def find_doc_problems(
    page: bytes,
    owner_reviewed: bool,
    owner: str,
    files: frozenset[str] | None,
) -> list[str]:
    """What breaks the spec's first screen, sections and Where to look rules, one plain line each. `files` holds every
    file and directory of the commit the doc describes; None when that commit cannot be read, so paths are not looked
    up."""
    outline = _DocOutline()
    problems: list[str] = []
    try:
        outline.feed(page.decode("utf-8", "replace"))
        outline.close()
    except (AssertionError, ValueError) as exc:
        line, _ = outline.getpos()
        return [f"its HTML cannot be read past line {line} ({exc}); fix the markup there"]
    headings = outline.headings
    text = page.decode("utf-8", "replace")
    body = read_doc_body(text)
    best_place_lines = list_best_place_lines(text)
    problems.extend(find_first_screen_problems(body, best_place_lines))
    if not best_place_lines:
        problems.append(
            f"it has no visible line that starts '{BEST_PLACE_LABEL}' and goes on with a sentence: where the change "
            "belongs, whose area that is and, if the PR is not there, why not and when it will be; for example "
            f"{BEST_PLACE_EXAMPLE}"
        )
    problems.extend(find_top_problems(body))
    problems.extend(find_filler_problems(body))
    problems.extend(find_section_rule_problems(text))
    problems.extend(find_password_problems(text))
    problems.extend(find_section_problems(headings))
    problems.extend(find_question_problems(text, body, headings))
    problems.extend(find_fields_problems(text))
    problems.extend(find_small_svg_text_problems(text))
    blocks = read_blocks(text)
    problems.extend(find_decision_problems(text, blocks.blocks, owner))
    if estimates := find_day_estimates("\n".join(" ".join(block.text) for block in blocks.blocks)):
        problems.append(map_estimates_to_problem(estimates))
    since = [index for index, text in enumerate(headings) if _CHANGES_SINCE_RE.search(text)]
    if since and not owner_reviewed:
        problems.append(
            f"it has '{headings[since[0]]}', but {owner} has not reviewed this PR yet: what changed is told in the "
            "sections themselves, and that section comes only after their review"
        )
    elif len(since) > 1:
        problems.append(f"'{CHANGES_SINCE}' is there {len(since)} times; it is one section, the last h2")
    elif since and since[0] != len(headings) - 1:
        problems.append(f"'{headings[since[0] + 1]}' comes after '{CHANGES_SINCE}', which is always the last h2")
    problems.extend(find_layer_problems(body))
    paths = [path for path in (map_row_to_path(row) for row in outline.rows if row) if path]
    for path, count in Counter(paths).items():
        if count > 1:
            problems.append(f"Where to look has {path} in {count} rows; one row per file")
    for path in dict.fromkeys(paths):
        if _NOT_FROM_ROOT_RE.search(path):
            problems.append(
                f"Where to look has a row for {path}, which is not a path from the repo root; the worktree path goes "
                "in a paragraph, not a row"
            )
        elif files is not None and path not in files:
            problems.append(
                f"Where to look has a row for {path}, which is no file or folder at the commit the doc describes: "
                "write the full path from the repo root"
            )
    return problems


_META_RE = re.compile(rb"<meta\b[^>]*>", re.I)
_PR_HEAD_NAME_RE = re.compile(rb"""\bname\s*=\s*["']?pr-head\b""", re.I)
_CONTENT_SHA_RE = re.compile(rb"""\bcontent\s*=\s*["']?([0-9a-fA-F]{7,40})\b""")


def read_doc_head(html: bytes) -> str:
    """The commit the doc says it was checked against, from <meta name="pr-head" content="<sha>">; empty without one."""
    for tag in _META_RE.findall(html):
        sha = _CONTENT_SHA_RE.search(tag)
        if _PR_HEAD_NAME_RE.search(tag) and sha:
            return sha.group(1).decode().lower()
    return ""


_FIXED_IN_RE = re.compile(r"\b(?:fixed\s+(?:in|by)|fix:)\s+`?([0-9a-f]{7,40})\b", re.I)
_GIT_ESCAPE_RE = re.compile(r"\\(?:([0-7]{3})|(.))")
FIXED_IN_BUDGET_S = 10.0


def _run_git(repo: str, deadline: float, *args: str) -> str | None:
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    try:
        done = subprocess.run(
            ["git", "-C", repo, "--literal-pathspecs", "-c", "core.quotepath=off", "-c", "color.ui=never", *args],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=left, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else None


def _read_diff_path(header: str) -> str | None:
    path = header.removeprefix("+++ ").rstrip("\t")
    if path.startswith('"') and path.endswith('"') and len(path) > 1:
        escapes = {"t": "\t", "n": "\n"}
        path = _GIT_ESCAPE_RE.sub(lambda m: chr(int(m[1], 8)) if m[1] else escapes.get(m[2], m[2]), path[1:-1])
    return path[2:] if path.startswith("b/") else None


def _read_added_lines(repo: str, deadline: float, sha: str) -> dict[str, set[str]]:
    shown = _run_git(
        repo,
        deadline,
        "show",
        sha,
        "-U0",
        "--format=",
        "--no-color",
        "--no-ext-diff",
        "--src-prefix=a/",
        "--dst-prefix=b/",
    )
    added: dict[str, set[str]] = {}
    path: str | None = None
    in_header = False
    for line in (shown or "").splitlines():
        if line.startswith("diff --git "):
            in_header, path = True, None
        elif in_header and line.startswith("+++ "):
            path = _read_diff_path(line)
        elif line.startswith("@@"):
            in_header = False
        elif not in_header and path and line.startswith("+") and line[1:].strip():
            added.setdefault(path, set()).add(line[1:].strip())
    return added


def _has_lost_fix(repo: str, deadline: float, head: str, path: str, lines: set[str]) -> bool:
    """True only when the file is at `head` and holds none of `lines`; a file missing there may have moved, and a
    failed git read proves nothing."""
    if not _run_git(repo, deadline, "ls-tree", "--name-only", head, "--", path):
        return False
    now = _run_git(repo, deadline, "cat-file", "blob", f"{head}:{path}")
    return now is not None and not lines & {line.strip() for line in now.splitlines()}


def _find_fixed_in_shas(text: str) -> list[str]:
    shas = [
        match[1].lower()
        for sentence in split_sentences(text)
        if not HEDGE_RE.search(sentence)
        for match in _FIXED_IN_RE.finditer(sentence)
    ]
    return list(dict.fromkeys(shas))


_HOW_TO_TEST_RE = re.compile(r"<(?:h[23]|details[^>]*>\s*<summary)[^>]*>(?:\s*<[^>]+>)*\s*how to test\b", re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def find_missing_how_to_test(page: str) -> list[str]:
    """A warning when the doc of a PR with a sandbox has no 'How to test' h2/h3 heading or <details> summary."""
    if _HOW_TO_TEST_RE.search(_HTML_COMMENT_RE.sub("", page)):
        return []
    return [
        "the PR has a sandbox but the doc has no 'How to test' section: numbered steps through the feature's UI flow"
    ]


def find_lost_fixes(page: str, repo: str, head: str) -> list[str]:
    """One line per 'fixed in <sha>' claim in the doc, folds included (the Reviews part keeps its outcomes there),
    whose commit's added lines in a file are all gone from that file at `head`: a later merge may have replaced the
    fix. A sentence that negates or hedges the claim, a sha the repo lacks, a file missing at `head` and any failed or
    slow git read leave the claim alone."""
    deadline = time.monotonic() + FIXED_IN_BUDGET_S
    if _run_git(repo, deadline, "rev-parse", "--verify", f"{head}^{{commit}}") is None:
        return []
    return [
        f"'fixed in {sha}' is not at the head: its changes to {path} are gone"
        for sha in _find_fixed_in_shas("".join(_read_visible(page).text_with_folds))
        for path, lines in _read_added_lines(repo, deadline, sha).items()
        if _has_lost_fix(repo, deadline, head, path, lines)
    ]


def list_files_at(repo: str, commit: str) -> frozenset[str] | None:
    try:
        listed = subprocess.run(
            ["git", "-C", repo, "ls-tree", "-r", "-t", "--name-only", "-z", commit],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=60, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listed.returncode != 0:
        return None
    return frozenset(name for name in listed.stdout.decode("utf-8", "replace").split("\0") if name)


DOC_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}
SECRET_SCAN_LIMIT = 2000
_SECRET_SCAN_SKIPPED_DIRS = {".git", "node_modules", ".venv"}


def _is_secret_dir_name(name: str) -> bool:
    name = name.casefold().removeprefix(".")
    return name in ("secret", "secrets") or name.startswith("credentials")


class SecretScanError(Exception):
    pass


def _is_secret_file_name(name: str) -> bool:
    name = name.casefold()
    return (
        name.endswith(".env")
        or name.startswith(".env.")
        or fnmatch.fnmatch(name, "*login*.json")
        or (name.startswith("credentials") and Path(name).suffix not in DOC_IMAGE_TYPES)
    )


def find_secret_files(folder: str) -> list[str]:
    """Names only, case-insensitive; raises SecretScanError when it cannot read a folder or the folder is too big."""
    found: list[str] = []
    seen = 0
    pending = [(folder, _is_secret_dir_name(Path(folder).resolve().name))]
    while pending:
        top, under_secret = pending.pop()
        try:
            with os.scandir(top) as entries:
                for entry in entries:
                    seen += 1
                    if seen > SECRET_SCAN_LIMIT:
                        raise SecretScanError(
                            f"the doc's folder is too big to check for secrets (over {SECRET_SCAN_LIMIT} files): "
                            "keep the doc and its images in a folder of their own"
                        )
                    is_dir = entry.is_dir(follow_symlinks=False)
                    secret_dir = is_dir and _is_secret_dir_name(entry.name)
                    if under_secret or secret_dir or (not is_dir and _is_secret_file_name(entry.name)):
                        found.append(os.path.relpath(entry.path, folder))
                    if is_dir and entry.name not in _SECRET_SCAN_SKIPPED_DIRS:
                        pending.append((entry.path, under_secret or secret_dir))
        except OSError as exc:
            raise SecretScanError(f"cannot check {top} for secrets: {exc}") from exc
    return sorted(found)


def map_folder_to_secret_refusal(folder: str) -> str:
    try:
        found = find_secret_files(folder)
    except SecretScanError as exc:
        return str(exc)
    if not found:
        return ""
    return (
        "the doc's folder holds files that look like secrets: "
        + ", ".join(found)
        + "; move them out of it, nothing is registered"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a review doc as `guild review doc` does, with its default limits; exit 1 on any problem."
    )
    parser.add_argument("file", help="the review doc, an HTML file")
    parser.add_argument("--base", default="main", help="the PR's base branch (default: main)")
    parser.add_argument(
        "--repo", default=".", help="a checkout that has the PR's commits, for Where to look paths (default: .)"
    )
    parser.add_argument(
        "--owner-reviewed", action="store_true", help="the owner has reviewed the PR: allows the Changes since section"
    )
    parser.add_argument(
        "--sandbox", action="store_true", help="the PR has a sandbox: warn when the doc lacks How to test"
    )
    parser.add_argument("--pr", metavar="OWNER/REPO#N", help="the doc's PR (N alone works): other PRs are refused")
    args = parser.parse_args(argv)
    refusal = map_folder_to_secret_refusal(str(Path(args.file).parent))
    if refusal:
        print(refusal, file=sys.stderr)
        return 1
    try:
        with open(args.file, "rb") as f:
            page = f.read()
    except OSError as exc:
        print(f"cannot read {args.file}: {exc}", file=sys.stderr)
        return 2
    # As registration does: the paths at the commit the doc names, else at the PR's head, here the checkout's.
    commit = read_doc_head(page) or "HEAD"
    files = list_files_at(args.repo, commit)
    install_config = read_install_config()
    problems = find_doc_problems(page, args.owner_reviewed, "the owner", files)
    if args.pr is not None:
        own_repo, _, own_number = args.pr.rpartition("#")
        if not own_number.isdigit():
            parser.error("--pr takes OWNER/REPO#N or N")
        problems.extend(find_other_pr_problems(page.decode("utf-8", "replace"), int(own_number), own_repo))
    not_run: list[str] = []
    ui_settings = read_install_ui_settings(install_config)
    if isinstance(ui_settings, str):
        not_run.append(f"the screenshot and sandbox checks of a UI change ({ui_settings})")
        problems.extend(find_data_image_problems(page.decode("utf-8", "surrogateescape")))
    else:
        text = page.decode("utf-8", "surrogateescape")
        images = list_doc_images(text, Path(args.file).parent)
        design = isinstance(install_config, dict) and install_config.get("review_design_section") is True
        found, unread = find_change_problems(
            text, images, Path(args.repo), args.base, commit, *ui_settings, design_section=design
        )
        problems.extend(found)
        for warning in unread:
            print(f"warning: {warning}")
    problems.extend(find_image_folder_problems(page.decode("utf-8", "replace"), Path(args.file).name))
    for problem in problems:
        print(f"- {problem}")
    for lost in find_lost_fixes(page.decode("utf-8", "replace"), args.repo, commit):
        print(f"warning: {lost}")
    for missing in find_missing_how_to_test(page.decode("utf-8", "replace")) if args.sandbox else []:
        print(f"warning: {missing}")
    if args.pr is None:
        print("note: other PR numbers were not looked for; pass --pr N as registration does", file=sys.stderr)
        not_run.append("other PR numbers (pass --pr)")
    if files is None:
        print(f"note: {args.repo} has no commit {commit}, so Where to look paths were not looked up", file=sys.stderr)
        not_run.append("Where to look paths (no such commit in --repo)")
    if problems:
        return 1
    if not_run:
        print(f"passes the checks it ran; not run: {'; '.join(not_run)}")
    else:
        print("passes the checks guild review doc runs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
