"""The checks `guild review doc` runs on a review doc. Standard library only: a host without guild runs this file
as it is, `python3 review_doc_check.py <doc.html>`, from the copy bridge puts in its bridge skill folder."""

import argparse
import fnmatch
import html
import json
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

IN_SHORT = "In short"
ORIGIN = "Where this came from"
USER_STORY = "User story"
MIN_STORY_STEPS = 3
CHANGES_SINCE = "Changes since the last review"
_IN_SHORT_RE = re.compile(r"^\W*in short\b", re.I)
_USER_STORY_RE = re.compile(r"^\W*user story\b", re.I)
_CHANGES_SINCE_RE = re.compile(r"\bsince (?:the |your |my )?(?:last |previous )?review\b", re.I)
_WHERE_TO_LOOK_RE = re.compile(r"^\W*where to look\b", re.I)
_NOT_FROM_ROOT_RE = re.compile(r"^(?:/|~|…)|(?:^|/)\.{1,3}(?:/|$)")
_LINE_SUFFIX_RE = re.compile(r":\d[\d,\s\u2013-]*$")
_WHAT_CHANGES_RE = re.compile(r"^\W*what changes\b", re.I)
_CHECKS_RE = re.compile(r"^[\W\d]*(?:checks|verified)\b", re.I)
_VERIFIED_PART_RE = re.compile(r"^[\W\d]*verified\b", re.I)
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
_LOOSE_CHECK_RE = re.compile(r"^[\W\d]*(?:tests|reviews|verified)\b", re.I)
_SUMMARY_ID_RE = re.compile(r"^\W*[A-Z]{1,2}\d{1,3}(?:[.:)]|\s+[-\u2013\u2014])\s")
_CLOSE_BREAK = "What else could break"
_WORKS = "How it works"
_RISKS = "Costs and risks"
_CHANGES = "What changes and why"
_SECTION_RES = {
    _CHANGES: _WHAT_CHANGES_RE,
    _WORKS: re.compile(r"^[\W\d]*how it works\b", re.I),
    _RISKS: re.compile(r"^[\W\d]*costs? and risks?\b", re.I),
    "Fields": _FIELDS_RE,
    _CLOSE_BREAK: re.compile(r"^[\W\d]*what else could break\b", re.I),
    "Root cause": re.compile(r"^[\W\d]*root cause\b", re.I),
    "No behaviour change": re.compile(r"^[\W\d]*no behaviou?r change\b", re.I),
    "Rollout": re.compile(r"^[\W\d]*rollout\b", re.I),
    "How this will be used": re.compile(r"^[\W\d]*how this will be used\b", re.I),
    "Differences from the original": re.compile(r"^[\W\d]*differences from the original\b", re.I),
}
_REUSE_RE = re.compile(r"\breuse\s*:", re.I)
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
_FIRST_READER_PASSED_RE = re.compile(
    r"\bfirst[- ]reader\b(?![^.;]*\b(?:not|never|failed|pending)\b)[^.;]*\b(?:pass|explain(?:s|ed)? right)", re.I
)
_ORIGIN_RE = re.compile(r"^\W*where this came from\b", re.I)
_NAMING_CHECK_PASSED_RE = re.compile(r"\bnaming check:\s*passed\b", re.I)
# After this round, a reader's further findings are listed in the doc instead of rewritten away.
READER_ROUND_CAP = 3
_TOP_SECTIONS = ("short", "story", "changes")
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


@dataclass(frozen=True)
class PrType:
    name: str
    signal: re.Pattern[str]
    sections: tuple[str, ...]
    """The h2s a PR of this type needs, beyond In short, Where to look and Checks."""
    reuse: bool = False
    """Adds a model, helper or concept, so What else could break says which existing one looks alike."""


PR_TYPES = (
    PrType(
        "model / contract",
        re.compile(r"\bmodel|\bcontract|\bschema", re.I),
        (_CHANGES, "Fields", _CLOSE_BREAK, _RISKS),
        reuse=True,
    ),
    PrType("refactor", re.compile(r"\brefactor", re.I), (_CHANGES, "No behaviour change", _CLOSE_BREAK)),
    PrType("bug fix", re.compile(r"\bbug\b|\bfix", re.I), (_CHANGES, "Root cause", _CLOSE_BREAK, _RISKS)),
    PrType("new feature", re.compile(r"\bfeature", re.I), (_CHANGES, _CLOSE_BREAK, _WORKS, _RISKS), reuse=True),
    PrType("infra / chart", re.compile(r"\binfra|\bchart", re.I), (_CHANGES, "Rollout", _CLOSE_BREAK, _RISKS)),
    PrType("docs only", re.compile(r"\bdocs?\b", re.I), ()),
    PrType(
        "enabling",
        re.compile(r"\benabl", re.I),
        (_CHANGES, "How this will be used", "Rollout", _CLOSE_BREAK, _RISKS),
    ),
    PrType("backport", re.compile(r"\bbackport", re.I), ("Differences from the original",)),
)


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
    its data-status and the dt labels of its details."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables = 0
        self.fields: list[tuple[str, str | None, list[str]]] = []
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
            if self._field is None and "field" in (dict(attrs).get("class") or "").split():
                self._field, self._field_depth = ([], dict(attrs).get("data-status"), []), self._details
        elif tag == "summary" and self._field is not None and not self._field[0]:
            self._in_summary = True
        elif tag in ("dt", "dd") and self._field is not None:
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
            self._in_summary = False
        elif tag in ("dt", "dl"):
            self._end_dt()
        elif tag == "details" and self._details:
            self._end_dt()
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
        if self._field is not None and self._dt is not None:
            self._field[2].append(" ".join("".join(self._dt).split()))
        self._dt = None

    def _end_cell(self) -> None:
        if self._cell is not None and self._header is not None:
            self._header.append(" ".join("".join(self._cell).split()))
        self._cell = None


FIELD_STATUSES = ("new", "changed", "removed")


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
    return problems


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


FOOTER_MAX_WORDS = 40
"""A footer this short (the line of other PRs' numbers) is left out of the visible words; a longer one counts."""


@dataclass
class DocBody:
    """What the doc shows before anything is opened, and the text of each h2 section, folds included."""

    pr_type: str = ""
    """What <meta name="pr-type"> declares."""
    has_verdict_strip: bool = False
    intro: list[str] = field(default_factory=list[str])
    """The paragraphs before the first h2, outside closed folds."""
    visible_words: int = 0
    """Words outside closed folds (fold summaries count), diagrams, code blocks, Fields and a short footer."""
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
        self._in_fields = False
        self._footer = 0
        self._visible: list[str] = []
        self._footer_text: list[str] = []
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
        if tag == "footer":
            self._footer += 1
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
        elif tag == "meta" and dict(attrs).get("name") == "pr-type":
            self.body.pr_type = " ".join((dict(attrs).get("content") or "").split())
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
        if tag == "footer":
            self._footer = max(0, self._footer - 1)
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
        if tag == "meta":
            self.handle_starttag(tag, attrs)
        elif not self._unread and tag not in _INLINE_TAGS:
            self._space()

    def handle_data(self, data: str) -> None:
        if self._unread:
            return
        for part in (self._heading, self._section, self._summary, self._intro):
            if part is not None:
                part.append(data)
        if not self._folded() and not self._in_fields:
            (self._footer_text if self._footer else self._visible).append(data)

    def close(self) -> None:
        super().close()
        self._end_heading()
        self._end_section()
        self._end_intro()
        footer_words = count_words("".join(self._footer_text))
        self.body.visible_words = count_words("".join(self._visible)) + (
            footer_words if footer_words > FOOTER_MAX_WORDS else 0
        )

    def _space(self) -> None:
        self.handle_data(" ")

    def _end_heading(self) -> None:
        if self._heading is not None:
            self._section_name = " ".join("".join(self._heading).split())
            self._in_fields = bool(_FIELDS_RE.match(self._section_name))
            self._section, self._heading = [], None

    def _end_section(self) -> None:
        if self._section is not None:
            self.body.sections.setdefault(self._section_name, " ".join("".join(self._section).split()))
        self._section = None
        self._in_fields = False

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


def find_top_problems(body: DocBody) -> list[str]:
    """Above In short: the line counts, and a You decide paragraph only when the owner has something to decide."""
    problems: list[str] = []
    if body.has_verdict_strip:
        problems.append(
            f"it has a verdict strip (<dl class=\"verdict\">); remove it: above '{IN_SHORT}' go only the title, "
            f"'{_LINES_CHANGED}' and, when there is a decision, a 'You decide:' paragraph; the type goes in "
            '<meta name="pr-type">'
        )
    if not any(_LINES_CHANGED_RE.fullmatch(paragraph) for paragraph in body.intro):
        problems.append(f"it has no paragraph '{_LINES_CHANGED}' before '{IN_SHORT}', with the two counts as numbers")
    return problems


def read_pr_types(body: DocBody) -> list[PrType]:
    return [kind for kind in PR_TYPES if kind.signal.search(body.pr_type)]


def find_section_problems(body: DocBody, headings: list[str]) -> list[str]:
    """Sections follow the PR's type; Tests, Reviews and Verified sit folded under Checks."""
    problems: list[str] = []
    kinds = read_pr_types(body)
    if not kinds:
        problems.append(
            f'its <meta name="pr-type" content="{_shorten(body.pr_type)}"> names no PR type; use one or two of: '
            f"{', '.join(kind.name for kind in PR_TYPES)}"
        )
    missing: dict[str, str] = {}
    for kind in kinds:
        for needed in kind.sections:
            if not any(_SECTION_RES[needed].match(text) for text in headings):
                missing.setdefault(needed, kind.name)
    problems.extend(
        f"{'an' if kind[0] in 'aeiou' else 'a'} {kind} PR has no '{needed}' h2" for needed, kind in missing.items()
    )
    if any(kind.reuse for kind in kinds):
        close = next((text for name, text in body.sections.items() if _SECTION_RES[_CLOSE_BREAK].match(name)), None)
        if close is not None and not _REUSE_RE.search(close):
            problems.append(
                f"'{_CLOSE_BREAK}' has no Reuse line: a PR that adds a model, helper or concept names the existing "
                "one closest to it, and whether it was reused or why not"
            )
    for text in headings:
        if _LOOSE_CHECK_RE.match(text):
            problems.append(
                f"'{text}' is an h2; Tests, Reviews and Verified are h3s inside the folded '{CHECKS}' section"
            )
    if not any(_WHERE_TO_LOOK_RE.match(text) for text in headings):
        problems.append("it has no 'Where to look' h2: the files in reading order, each with what to check there")
    if not any(_OWN_CHECKS_RE.match(text) for text in headings):
        problems.append(
            f"it has no '{CHECKS}' h2: Tests, Reviews and Verified sit in one fold under it, its summary line the "
            "verdict"
        )
    return problems


def find_origin_problems(body: DocBody) -> list[str]:
    if any(_ORIGIN_RE.match(paragraph) for paragraph in body.intro):
        return []
    return [
        f"it has no '{ORIGIN}' part right after the top lines: a bold lead paragraph before '{IN_SHORT}', "
        "saying who or what raised the task (with date and link), the harm seen and why now; each term an outsider "
        'would not know is wrapped as <abbr title="plain words">term</abbr> at first use'
    ]


def find_naming_check_problems(body: DocBody) -> list[str]:
    checks = next((text for name, text in body.sections.items() if _OWN_CHECKS_RE.match(name)), "")
    if _NAMING_CHECK_PASSED_RE.search(checks):
        return []
    return [
        f"{CHECKS} does not say 'naming check: passed': once per PR head that adds or renames names, a fresh "
        "subagent gets the diff and the names already decided, and lists only the other names that fail: an existing "
        "term in the codebase, not plain common English, or a new term not needed; rename what fails, then say it "
        f"under {CHECKS} with the renames made"
    ]


def find_layer_problems(body: DocBody, limits: "PlainLimits") -> list[str]:
    problems: list[str] = []
    if body.visible_words > limits.visible_words:
        problems.append(
            f"it shows {body.visible_words} words before anything is opened (Fields left out), over "
            f"{limits.visible_words}; fold detail under one-line summaries and cut what the reader does not need"
        )
    ids = [match.group(0).strip() for summary in body.summaries if (match := _SUMMARY_ID_RE.match(summary))]
    if ids:
        problems.append(
            f"{len(ids)} fold summaries start with an id ({', '.join(ids[:4])}{', …' if len(ids) > 4 else ''}); start "
            "each with its point, the id after it if kept"
        )
    return problems


@dataclass
class VisibleTop:
    """What the owner reads before opening anything: In short, User story if any and What changes and why, without
    the bodies of folds, diagrams, code blocks and marks. `blocks` are paragraphs, list items, table cells and fold
    summaries as text."""

    blocks: list[str] = field(default_factory=list[str])
    bullets: list[str] = field(default_factory=list[str])
    """In short's top-level list items, each with all of its visible text."""
    story_steps: int | None = None
    """User story's visible top-level items of numbered lists; None when the second h2 is not User story."""


class _TopReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.top = VisibleTop()
        self.verified: list[str] = []
        self._section = ""
        self._sections = 0
        self._in_heading = False
        self._heading: list[str] = []
        self._unread = 0
        self._marks = 0
        self._span_marks: list[bool] = []
        self._details: list[list[bool]] = []
        """Per details element we are in: [has the open attribute, inside its summary now]."""
        self._lists = 0
        self._ordered = False
        self._block: list[str] = []
        self._bullet: list[str] | None = None
        self._part: list[str] | None = None
        self._in_verified = False
        """Under Checks, only its Verified part says the first reader passed; an old Verified h2 says it anywhere."""

    def _reading(self) -> bool:
        return self._section in _TOP_SECTIONS and not self._unread and not self._marks and not self._folded()

    def _folded(self) -> bool:
        return any(not opened and not in_summary for opened, in_summary in self._details)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _UNREAD_TAGS:
            self._unread += 1
            return
        if self._unread:
            return
        if tag == "h3" and self._section == "verified":
            self._part = []
            return
        if tag == "h2" and not self._folded():
            if self._in_heading:
                self._end_heading()
            self._end_block()
            self._end_bullet()
            self._in_heading, self._heading = True, []
            return
        if tag == "br":
            self.handle_data(" ")
            return
        if tag == "span":
            is_mark = "mark" in (dict(attrs).get("class") or "").split()
            self._span_marks.append(is_mark)
            self._marks += is_mark
            return
        if _BLOCK_TAG_RE.fullmatch(tag):
            self._end_block()
        if tag == "details":
            self._details.append(["open" in dict(attrs), False])
        elif tag == "summary" and self._details:
            self._details[-1][1] = True
        elif tag in ("ul", "ol"):
            self._lists += 1
            if self._lists == 1:
                self._ordered = tag == "ol"
        elif tag == "li" and self._lists == 1 and not self._folded():
            if self._section == "short":
                self._end_bullet()
                self._bullet = []
            elif self._section == "story" and self._ordered and self.top.story_steps is not None:
                self.top.story_steps += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br" and not self._unread:
            self.handle_data(" ")
        elif _BLOCK_TAG_RE.fullmatch(tag) and not self._unread:
            self._end_block()

    def handle_endtag(self, tag: str) -> None:
        if tag in _UNREAD_TAGS:
            self._unread = max(0, self._unread - 1)
            return
        if self._unread:
            return
        if tag == "h2" and self._in_heading:
            self._end_heading()
            return
        if tag == "h3" and self._part is not None:
            self._in_verified = bool(_VERIFIED_PART_RE.match(" ".join("".join(self._part).split())))
            self._part = None
            return
        if tag == "span":
            if self._span_marks:
                self._marks -= self._span_marks.pop()
            return
        if _BLOCK_TAG_RE.fullmatch(tag):
            self._end_block()
        if tag == "summary" and self._details:
            self._details[-1][1] = False
        elif tag == "details" and self._details:
            self._details.pop()
        elif tag in ("ul", "ol") and self._lists:
            if self._lists == 1:
                self._end_bullet()
            self._lists -= 1
        elif tag == "li" and self._lists == 1:
            self._end_bullet()

    def handle_data(self, data: str) -> None:
        if self._unread:
            return
        if self._in_heading:
            self._heading.append(data)
        elif self._part is not None:
            self._part.append(data)
        elif self._section == "verified" and self._in_verified and not self._marks:
            self.verified.append(data)
        elif self._reading():
            self._block.append(data)
            if self._bullet is not None:
                self._bullet.append(data)

    def close(self) -> None:
        super().close()
        if self._in_heading:
            self._end_heading()
        self._end_block()
        self._end_bullet()

    def _end_heading(self) -> None:
        self._in_heading = False
        text = " ".join("".join(self._heading).split())
        self._sections += 1
        if self._sections == 1 and _IN_SHORT_RE.match(text):
            self._section = "short"
        elif self._sections == 2 and _USER_STORY_RE.match(text):
            self._section = "story"
            self.top.story_steps = 0
        elif self._section in _TOP_SECTIONS and _WHAT_CHANGES_RE.match(text):
            self._section = "changes"
        elif _CHECKS_RE.match(text):
            self._section = "verified"
            self._in_verified = bool(_VERIFIED_PART_RE.match(text))
        else:
            self._section = "done" if self._section in _TOP_SECTIONS else ""
        self._lists = 0
        self._details = []

    def _end_block(self) -> None:
        text = " ".join("".join(self._block).split())
        if text:
            self.top.blocks.append(text)
        self._block = []
        if self._bullet is not None:
            self._bullet.append(" ")
        if self._section == "verified":
            self.verified.append(" ")

    def _end_bullet(self) -> None:
        if self._bullet is not None:
            self.top.bullets.append(" ".join("".join(self._bullet).split()))
            self._bullet = None


def read_visible_top(page: bytes) -> tuple[VisibleTop, str]:
    """The visible top, and the text of the Checks section, folds included."""
    reader = _TopReader()
    try:
        reader.feed(page.decode("utf-8", "replace"))
        reader.close()
    except (AssertionError, ValueError):
        pass
    return reader.top, " ".join("".join(reader.verified).split())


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


def list_top_sentences(top: VisibleTop) -> list[str]:
    return [sentence for block in top.blocks for sentence in split_into_sentences(block)]


@dataclass(frozen=True)
class PlainLimits:
    bullets: int
    bullet_words: int
    sentence_words: int
    visible_words: int


DEFAULT_LIMITS = PlainLimits(bullets=5, bullet_words=25, sentence_words=30, visible_words=900)


def find_plainness_problems(top: VisibleTop, limits: PlainLimits) -> list[str]:
    problems: list[str] = []
    if len(top.bullets) > limits.bullets:
        problems.append(f"{IN_SHORT} has {len(top.bullets)} bullets; at most {limits.bullets}")
    for bullet in top.bullets:
        words = count_words(bullet)
        if words > limits.bullet_words:
            problems.append(
                f"an {IN_SHORT} bullet has {words} words, over {limits.bullet_words}; keep the point and fold the "
                f'rest: "{_shorten(bullet)}"'
            )
    for sentence in list_top_sentences(top):
        words = count_words(sentence)
        if words > limits.sentence_words:
            problems.append(
                f"a sentence above the folds has {words} words, over {limits.sentence_words}; split it or fold it: "
                f'"{_shorten(sentence)}"'
            )
    return problems


def find_story_problems(headings: list[str], steps: int | None) -> list[str]:
    """`headings` are every h2, folded ones too; `steps` is None when the second visible h2 is not User story. A doc
    without a User story passes: only a PR that changes what a person does or sees has one."""
    if steps is None:
        story = [index for index, text in enumerate(headings) if _USER_STORY_RE.match(text)]
        if not story or story[0] == 0:
            return []
        if story[0] == 1:
            return [f"'{USER_STORY}' is inside a fold; it is a visible h2, right after '{IN_SHORT}'"]
        return [f"'{USER_STORY}' comes after '{headings[story[0] - 1]}'; it is the h2 right after '{IN_SHORT}'"]
    if steps < MIN_STORY_STEPS:
        return [
            f"'{USER_STORY}' has {steps} numbered steps; at least {MIN_STORY_STEPS}, as items of an <ol> outside "
            "closed folds, each what the person does and sees today and after this PR"
        ]
    return []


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


def list_doc_images(text: str, source_dir: Path) -> list[str]:
    """The image files the doc names by a bare file name that exist beside its source."""
    found: list[str] = []
    for name in dict.fromkeys(_DOC_IMAGE_SRC_RE.findall(text)):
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


def count_changed_lines(worktree: Path, base: str, commit: str) -> dict[str, int] | None:
    """Added + deleted lines per file the PR changes against its base; None when they cannot be read."""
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
                counts[path] = (int(added) + int(deleted)) if added.isdigit() and deleted.isdigit() else 0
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
) -> list[str]:
    """What registration checks against the PR's changed files in `worktree`: the screenshots and the sandbox link a
    UI change needs. `images` are the doc's image files beside it (list_doc_images). A PR under the large size gets no
    worktree, so `queue_files`, the paths the queue read from GitHub, stand in: they show a change has no UI file, but
    no line counts, so a UI file still refuses."""
    changed = list_changed_files(worktree, base, commit) if worktree else None
    shots = [name for name in images if Path(name).suffix.lower() in RASTER_SUFFIXES]
    counts = count_changed_lines(worktree, base, commit) if worktree and ui_paths else None
    if changed is None and queue_files:
        changed = queue_files
        if not any(_is_counted_ui_file(path, ui_paths) for path in queue_files):
            counts = {}
    problems = find_screenshot_problems(page, changed, ui_paths, shots)
    return problems + find_sandbox_problems(page, counts, ui_paths, (*REVIEW_LOCKFILES, *generated_files))


def read_install_config() -> dict[str, object] | str:
    """The config file registration reads (its path as bridge.config.config_path gives it); otherwise why it cannot be
    read here."""
    path = Path(os.environ.get("BRIDGE_CONFIG") or Path.home() / ".config/bridge/config.toml")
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


def find_sandbox_problems(
    page: str,
    line_counts: dict[str, int] | None,
    ui_paths: tuple[str, ...],
    skipped: tuple[str, ...],
) -> list[str]:
    """A PR with SANDBOX_MIN_UI_LINES or more changed lines in UI files (tests, stories, snapshots and `skipped` base
    names left out) shows a sandbox link (find_sandbox_urls) outside any closed <details>; the sandbox lane makes
    those links and the owner opens them, so they are not fetched here. `line_counts` is added + deleted per changed
    file; None when they cannot be read, which refuses: it comes from a separate git call than the file names."""
    if not ui_paths:
        return []
    if line_counts is None:
        return [
            "the PR's changed line counts cannot be read, so the doc cannot be checked for the sandbox link a big UI "
            "change needs: register it again once the PR has its review worktree (a PR under 100 lines never gets "
            "one and needs no doc: its review list goes in the PR body)"
        ]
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


def find_screenshot_problems(
    page: str, changed: list[str] | None, ui_paths: tuple[str, ...], shots: list[str]
) -> list[str]:
    """A PR that changes UI code (a file under a configured glob that is not a test) ships a doc with a screenshot: a
    raster image (`shots`, the doc's png/jpg/jpeg/webp files that exist beside it). `changed` is the PR's changed
    files; None or empty when they cannot be read, which refuses, as UI code cannot be ruled out."""
    if not ui_paths:
        return []
    if not changed:
        return [
            "the PR's changed files cannot be read (it has no review worktree yet, or the worktree lacks its commits), "
            "so the doc cannot be checked for the screenshots a UI change needs: register it again once the PR has "
            "its review worktree (a PR under 100 lines never gets one and needs no doc: its review list goes in the "
            "PR body)"
        ]
    ui = [
        path
        for path in changed
        if not _TEST_PATH_RE.search(path)
        and not _NO_SCREEN_PATH_RE.search(path)
        and any(fnmatch.fnmatchcase(path, glob) for glob in ui_paths)
    ]
    if not ui:
        return []
    if shots and not set(shots) & read_visible_image_names(page):
        return [
            f"the PR changes UI code ({ui[0]}{f' and {len(ui) - 1} more' if len(ui) > 1 else ''}) and the doc's "
            "screenshots are all inside a closed <details>: put at least one outside any fold, visible on opening"
        ]
    if shots:
        return []
    return [
        f"the PR changes UI code ({ui[0]}{f' and {len(ui) - 1} more' if len(ui) > 1 else ''}) but the doc has no "
        "screenshot: take them of the changed screens, today and after, on the sandbox or locally with Playwright in "
        "a hidden window, save them as png, jpg or webp files beside the doc and show them with "
        '<img src="name.png"> (an svg, a data: image or a missing file does not count)'
    ]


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


ROUNDS_SUFFIX = ".reader-rounds"
"""A review doc's first-reader rounds sit beside it, one JSON line per round:
{"round": 2, "terms": ["..."], "explained": "right", "substance": 0}.
substance counts the round's substance findings; a line from before it was recorded reads as None, unknown."""


def read_reader_rounds(doc: str) -> list[tuple[int, list[str], str, int | None]]:
    """The recorded rounds of the first reader for the doc at this path, oldest first; none when nothing is recorded."""
    try:
        with open(doc + ROUNDS_SUFFIX, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    rounds: list[tuple[int, list[str], str, int | None]] = []
    for line in lines:
        try:
            entry = json.loads(line)
            substance = entry.get("substance")
            rounds.append(
                (
                    int(entry["round"]),
                    [str(term) for term in entry["terms"]],
                    str(entry.get("explained", "")),
                    None if substance is None else int(substance),
                )
            )
        except (ValueError, KeyError, TypeError):
            continue
    return rounds


def record_reader_round(doc: str, number: int, terms: list[str], explained: str, substance: int) -> None:
    with open(doc + ROUNDS_SUFFIX, "a", encoding="utf-8") as f:
        f.write(json.dumps({"round": number, "terms": terms, "explained": explained, "substance": substance}) + "\n")


FREE_ROUNDS = 3
"""Rounds a doc may record without an allowance; more readers than this mean the doc's top needs rework."""


def read_round_allowance(doc: str) -> int:
    """The highest round recorded as allowed for this doc, FREE_ROUNDS when none."""
    allowed = FREE_ROUNDS
    try:
        with open(doc + ROUNDS_SUFFIX, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return allowed
    for line in lines:
        try:
            allowed = max(allowed, int(json.loads(line)["allow_rounds"]))
        except (ValueError, KeyError, TypeError):
            continue
    return allowed


def record_round_allowance(doc: str, up_to: int, reason: str) -> None:
    with open(doc + ROUNDS_SUFFIX, "a", encoding="utf-8") as f:
        f.write(json.dumps({"allow_rounds": up_to, "reason": reason}) + "\n")


_CLICK_TERM_RE = re.compile(r"<(ins|abbr)\b[^>]*>.*?</\1>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]*>")


def have_reader_rounds_ended(rounds: list[tuple[int, list[str], str, int | None]]) -> bool:
    """Two rounds in a row found no substance and the last explained right; an unknown count never ends them."""
    return len(rounds) >= 2 and rounds[-1][2] == "right" and all(r[3] == 0 for r in rounds[-2:])


def explain_reader_round_stop(rounds: list[tuple[int, list[str], str, int | None]]) -> str:
    before, number = rounds[-2][0], rounds[-1][0]
    return (
        f"no more reader rounds: rounds {before} and {number} found no substance and round {number} "
        "explained right; list any terms still open under an 'Open reader notes' part at the top and register"
    )


def find_bare_terms(text: str, terms: list[str]) -> list[str]:
    """The terms the doc still has outside a click term (<abbr title=...> or <ins title=...>)."""
    plain = html.unescape(_TAG_RE.sub(" ", _CLICK_TERM_RE.sub(" ", text))).casefold()
    return [term for term in terms if term.casefold() in plain]


def find_first_reader_problems(
    verified: str, rounds: list[tuple[int, list[str], str, int | None]], text: str
) -> list[str]:
    if _FIRST_READER_PASSED_RE.search(verified):
        if not rounds:
            return [
                f"{CHECKS} says the first reader passed, but no round is recorded: after each reader, run "
                "review_doc_check.py <doc> --reader-round N --explained right|wrong --substance N [--term T ...] with "
                "every term it flagged"
            ]
        number, terms, explained, _ = rounds[-1]
        if explained != "right":
            return [
                f"{CHECKS} says the first reader passed, but round {number} is not recorded as explained right "
                "(--explained right): rewrite, ask a new reader and record its round"
            ]
        if (
            not have_reader_rounds_ended(rounds)
            and number <= READER_ROUND_CAP
            and (bare := find_bare_terms(text, terms))
        ):
            return [
                f"{CHECKS} says the first reader passed, but round {number} flagged terms the doc still uses bare "
                f"({', '.join(bare[:3])}): wrap each as <abbr title=...>term</abbr> or drop it"
            ]
        return []
    if have_reader_rounds_ended(rounds):
        number = rounds[-1][0]
        return [f"{CHECKS} does not say the first reader passed in round {number}: {explain_reader_round_stop(rounds)}"]
    return [
        f"{CHECKS} does not say the first reader (with the reader profile) passed: before registering, a fresh reader "
        "gets the reader profile, You decide if any, In short, User story if any, What changes and why, Fields if "
        "any, What else could break and the diff, and explains back what changes and why; wrong or vague means "
        "rewrite, and the doc says once it passed"
    ]


_BEFORE_LABEL_RE = re.compile(
    r"^\W*before(?:\s*/\s*after|\s+(?:and|vs\.?|&)\s+after|\s+this\s+(?:PR|change))?\b"
    r"(?:\W*$|\s*[:(\u2013\u2014]|\s+-\s)",
    re.I,
)
_COMMIT_RE = re.compile(r"`[0-9a-f]{7,40}`")
_DIAGRAM_SPLIT_RE = re.compile(r"[\[\](){}\"|\n;]|-->|---|==>|\bsubgraph\b")
_WHOLE_TAGS = frozenset({"table", "figure", "svg"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BRANCH_RE = re.compile(
    r"\bbranch\s+(?:`[^`]+`|['\"\u2018\u201c][^'\"\u2019\u201d\s]+|\w+(?:[/_.-]\w+)+|\w*\d[\w./-]*)|`[^`\s]+`\s+branch\b",
    re.I,
)
_HYPOTHETICAL_RE = re.compile(r"\bhypothetical", re.I)


_GLOSSARY_HEADING_RE = re.compile(r"^[\W\d]*(?:words used|(?:key )?terms|glossary|definitions)\b", re.I)
_TERM_PAIR_RE = re.compile(
    r"^(?!(?:scenario|who|handling|today|before|after)\b)[^\s:=]+(?:\s+[^\s:=]+){0,3}?\s*(?::\s|\s[\u2013\u2014-]\s|\s=\s)\S",
    re.I,
)
"""A 'Term: meaning.' sentence; the labels of a risk's parts and of a story step are not terms."""
MIN_GLOSSARY_PAIRS = 2
_LIST_TAGS = frozenset({"ul", "ol", "dl"})
_BR = "\x00"


@dataclass
class _Block:
    text: list[str] = field(default_factory=list[str])
    before: str = ""
    """Where its first Before is, as the refusal names it; empty when it shows none."""


class _BlockReader(HTMLParser):
    """The doc as blocks in reading order, the same blocks the plainness check reads (paragraphs, list items,
    headings, summaries), except that a table, a figure, an inline svg and a Mermaid source are one block each with
    everything inside them: a caption, an image's alt text and a diagram's labels belong to their figure. Inside a
    figure, each paragraph and heading is still read as its own line."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[_Block] = []
        self.glossaries: list[str] = []
        self._section = ""
        self._hidden = 0
        self._whole: list[tuple[str, bool]] = []
        """Open tables, figures and diagrams, each with whether it is a diagram."""
        self._block: _Block | None = None
        self._line: list[str] = []
        self._line_tag = ""
        """The tag that opened the line, when it is outside lists and tables: only a paragraph is read as prose."""
        self._lists = 0
        self._heading: list[str] | None = None
        self._terms: tuple[str, int, bool] | None = None
        """Inside a section titled like a glossary: its heading, the term pairs in its paragraphs, whether one
        paragraph was already refused on its own."""
        self._bold: list[str] | None = None
        self._rows: list[list[int]] = []
        """Per open table: [rows seen, cells seen in the current row]."""
        self._cell: list[str] | None = None
        self._header_cell = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
            return
        if self._hidden:
            return
        classes = (dict(attrs).get("class") or "").split()
        mermaid = any(name == "mermaid" or name.endswith("-mermaid") for name in classes)
        if tag in _WHOLE_TAGS or mermaid:
            if not self._whole:
                self._start_block()
            self._whole.append((tag, tag == "svg" or mermaid))
        elif _is_block(tag):
            if not self._whole:
                self._start_block()
            self._end_line(tag)
        if tag not in _INLINE_TAGS:
            self._add(" ")
        self._lists += tag in _LIST_TAGS
        if tag in _HEADING_TAGS:
            self._end_terms()
            self._heading = []
        elif tag in ("b", "strong"):
            self._bold = []
        elif tag == "br":
            self._line.append(_BR)
        elif tag == "code":
            self._add("`")
        elif tag == "img":
            alt = dict(attrs).get("alt") or ""
            self._add(f" {alt} ")
            self._check_diagram(alt)
        elif tag == "table":
            self._rows.append([0, 0])
        elif tag == "tr" and self._rows:
            self._end_cell()
            self._rows[-1] = [self._rows[-1][0] + 1, 0]
        elif tag in ("th", "td") and self._rows:
            self._end_cell()
            self._rows[-1][1] += 1
            self._header_cell = tag == "th" or self._rows[-1][0] <= 1 or self._rows[-1][1] == 1
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
            return
        if self._hidden:
            return
        if tag not in _INLINE_TAGS:
            self._add(" ")
        if tag in _HEADING_TAGS and self._heading is not None:
            text = " ".join("".join(self._heading).split())
            if tag == "h2":
                self._section = text
            if _BEFORE_LABEL_RE.match(text):
                self._mark(f"the heading '{text}'")
            if _GLOSSARY_HEADING_RE.match(text):
                self._terms = (text, 0, False)
            self._heading = None
        elif tag in ("b", "strong") and self._bold is not None:
            if _BEFORE_LABEL_RE.match(" ".join("".join(self._bold).split())):
                self._mark(self._where("a line"))
            self._bold = None
        elif tag == "code":
            self._add("`")
        elif tag in ("th", "td", "tr"):
            self._end_cell()
        if _is_block(tag) or tag in _WHOLE_TAGS:
            self._end_line("")
        if tag in _LIST_TAGS:
            self._lists = max(0, self._lists - 1)
        if any(opened == tag for opened, _ in self._whole):
            while self._whole and self._whole.pop()[0] != tag:
                pass
            if tag == "table" and self._rows:
                self._end_cell()
                self._rows.pop()
            if not self._whole:
                self._end_block()
        elif _is_block(tag) and not self._whole:
            self._end_block()

    def handle_data(self, data: str) -> None:
        if self._hidden:
            return
        self._add(data)
        for part in (self._line, self._heading, self._bold, self._cell):
            if part is not None:
                part.append(data)
        if any(diagram for _, diagram in self._whole):
            self._check_diagram(data)

    def close(self) -> None:
        super().close()
        self._end_cell()
        self._end_line("")
        self._end_block()
        self._end_terms()

    def _add(self, data: str) -> None:
        if self._block is None:
            self._block = _Block()
        self._block.text.append(data)

    def _mark(self, where: str) -> None:
        if self._block is None:
            self._block = _Block()
        self._block.before = self._block.before or where

    def _where(self, what: str) -> str:
        return f"{what} under '{self._section}'" if self._section else f"{what} before the first h2"

    def _check_diagram(self, text: str) -> None:
        if any(_BEFORE_LABEL_RE.match(piece.strip()) for piece in _DIAGRAM_SPLIT_RE.split(text)):
            self._mark(self._where("a diagram or image"))

    def _end_cell(self) -> None:
        if (
            self._cell is not None
            and self._header_cell
            and _BEFORE_LABEL_RE.match(" ".join("".join(self._cell).split()))
        ):
            self._mark(self._where("a table"))
        self._cell = None

    def _end_line(self, next_tag: str) -> None:
        """A line is the text from one block tag to the next: a paragraph, a list item, a caption."""
        lines = [" ".join(line.split()) for line in "".join(self._line).split(_BR)]
        text = " ".join(line for line in lines if line)
        if any(_BEFORE_LABEL_RE.match(line) for line in lines):
            self._mark(self._where("a line"))
        if self._line_tag == "p":
            pairs = sum(
                bool(_TERM_PAIR_RE.match(sentence)) for line in lines for sentence in split_into_sentences(line)
            )
            alone = pairs >= MIN_GLOSSARY_PAIRS
            if alone:
                self.glossaries.append(
                    f'{self._where("a paragraph")} ("{_shorten(text, 6)}") is a term list written as prose, with '
                    f"{pairs} 'term: meaning' pairs; make it a list (<ul> or <dl>) or a two-column table"
                )
            if self._terms is not None:
                heading, count, refused = self._terms
                self._terms = (heading, count + pairs, refused or alone)
        self._line = []
        self._line_tag = "" if self._lists or self._whole else next_tag

    def _end_terms(self) -> None:
        if self._terms is not None:
            heading, pairs, refused = self._terms
            if pairs >= MIN_GLOSSARY_PAIRS and not refused:
                self.glossaries.append(
                    f"'{heading}' defines {pairs} terms in paragraphs; make it a list (<ul> or <dl>) or a two-column "
                    "table"
                )
        self._terms = None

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


# A PR's head names real code as surely as a branch does: "#12 today", "PR #12 today", "acme/web#12 today".
_PR_TODAY_RE = re.compile(r"(?<![\w/])(?:PR\s*)?(?:[\w.-]+/[\w.-]+)?#\d+`? today\b", re.I)


def find_baseline_problems(reader: _BlockReader, base: str) -> list[str]:
    """Every Before says what it is: the base branch today, a named branch, or a hypothetical. A design alternative
    shown as Before reads as today's code. Its block, or the block just before or after it (the paragraph that
    introduces a table, a figure's caption under it), names the baseline."""
    base = base.removeprefix("origin/")
    names = "|".join(re.escape(name) for name in dict.fromkeys((base, "main")) if name)
    ref = rf"(?:origin/)?(?:{names})"
    after_name = r"(?![\w/-]|\.\w)"
    today = re.compile(rf"(?<![\w/-])`?{ref}`? today\b|\bon `?{ref}{after_name}|\(`?{ref}`?\)", re.I)
    problems: list[str] = []
    blocks = reader.blocks
    for index, block in enumerate(blocks):
        if not block.before:
            continue
        near = " ".join(" ".join("".join(part.text).split()) for part in blocks[max(0, index - 1) : index + 2])
        if any(pattern.search(near) for pattern in (today, _PR_TODAY_RE, _BRANCH_RE, _COMMIT_RE, _HYPOTHETICAL_RE)):
            continue
        problems.append(
            f"{block.before} shows a Before without saying what it is; say it there or in the paragraph or caption "
            f"next to it: '{base or 'main'} today', 'branch <name>' (the name in code), or "
            "'hypothetical'"
        )
    return list(dict.fromkeys(problems))


def map_row_to_path(text: str) -> str:
    """A row may point at lines (path:12-40); the file is what it names."""
    return _LINE_SUFFIX_RE.sub("", text).rstrip("/")


def find_doc_problems(
    page: bytes,
    owner_reviewed: bool,
    owner: str,
    files: frozenset[str] | None,
    limits: PlainLimits,
    base: str,
    rounds: list[tuple[int, list[str], str, int | None]],
    naming_check: bool = False,
    origin_check: bool = False,
) -> list[str]:
    """What breaks the spec's order, plainness and Where to look rules, one plain line each. `files` holds every file
    and directory of the commit the doc describes; None when that commit cannot be read, so paths are not looked up."""
    outline = _DocOutline()
    problems: list[str] = []
    try:
        outline.feed(page.decode("utf-8", "replace"))
        outline.close()
    except (AssertionError, ValueError) as exc:
        line, _ = outline.getpos()
        return [f"its HTML cannot be read past line {line} ({exc}); fix the markup there"]
    headings = outline.headings
    if not headings:
        problems.append(f"it has no h2 headings; it opens with the h2 '{IN_SHORT}'")
    elif not _IN_SHORT_RE.match(headings[0]):
        problems.append(
            f"its first h2 is '{headings[0]}'; it opens with '{IN_SHORT}', with only the title, the line counts and "
            "You decide before it"
        )
    text = page.decode("utf-8", "replace")
    body = read_doc_body(text)
    problems.extend(find_top_problems(body))
    problems.extend(find_section_problems(body, headings))
    if naming_check:
        problems.extend(find_naming_check_problems(body))
    if origin_check:
        problems.extend(find_origin_problems(body))
    top, verified = read_visible_top(page)
    problems.extend(find_story_problems(headings, top.story_steps))
    problems.extend(find_first_reader_problems(verified, rounds, text))
    problems.extend(find_fields_problems(text))
    problems.extend(find_small_svg_text_problems(text))
    blocks = read_blocks(text)
    problems.extend(find_baseline_problems(blocks, base))
    problems.extend(find_decision_problems(text, blocks.blocks, owner))
    problems.extend(blocks.glossaries)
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
    problems.extend(find_plainness_problems(top, limits))
    problems.extend(find_layer_problems(body, limits))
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
    parser.add_argument("--reader-round", type=int, metavar="N", help="record first reader round N and exit")
    parser.add_argument("--term", action="append", default=[], help="a term that round flagged (repeat per term)")
    parser.add_argument(
        "--allow-rounds", type=int, metavar="N", help="allow reader rounds up to N for this doc and exit"
    )
    parser.add_argument("--reason", default="", help="why more rounds are needed (with --allow-rounds)")
    parser.add_argument(
        "--explained",
        choices=("right", "wrong"),
        help="whether that round's explain-back was right (with --reader-round)",
    )
    parser.add_argument(
        "--substance",
        type=int,
        metavar="N",
        help="how many substance findings that round had: a real error, a wrong claim, a missed caller or risk; "
        "terms and wording are not substance (with --reader-round)",
    )
    args = parser.parse_args(argv)
    if args.allow_rounds is not None:
        if not args.reason.strip():
            parser.error("--allow-rounds needs --reason")
        record_round_allowance(args.file, args.allow_rounds, args.reason)
        print(f"allowed reader rounds up to {args.allow_rounds}")
        return 0
    if args.reader_round is not None:
        if args.explained is None:
            parser.error("--reader-round needs --explained right|wrong")
        if args.substance is None or args.substance < 0:
            parser.error("--reader-round needs --substance N, the round's substance findings (0 when none)")
        rounds = read_reader_rounds(args.file)
        if have_reader_rounds_ended(rounds):
            print(f"round {args.reader_round} not recorded: {explain_reader_round_stop(rounds)}")
            return 0
        # A round that still finds substance is worth its reader; a wrong one that finds none points at the top.
        if args.explained == "wrong" and args.substance == 0 and args.reader_round > read_round_allowance(args.file):
            print(
                f"round {args.reader_round} is over the {FREE_ROUNDS} readers a doc gets, explained wrong and found "
                f"no substance: rework the top; if more readers are needed, --allow-rounds {args.reader_round} "
                "--reason '...' first",
                file=sys.stderr,
            )
            return 1
        record_reader_round(args.file, args.reader_round, args.term, args.explained, args.substance)
        rounds.append((args.reader_round, args.term, args.explained, args.substance))
        if have_reader_rounds_ended(rounds):
            print(explain_reader_round_stop(rounds))
        else:
            print(f"recorded round {args.reader_round}: {len(args.term)} flagged terms, {args.substance} substance")
        return 0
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
    naming_check = isinstance(install_config, dict) and install_config.get("doc_naming_check") is True
    origin_check = isinstance(install_config, dict) and install_config.get("doc_origin_check") is True
    problems = find_doc_problems(
        page,
        args.owner_reviewed,
        "the owner",
        files,
        DEFAULT_LIMITS,
        args.base,
        read_reader_rounds(args.file),
        naming_check,
        origin_check,
    )
    if args.pr is not None:
        own_repo, _, own_number = args.pr.rpartition("#")
        if not own_number.isdigit():
            parser.error("--pr takes OWNER/REPO#N or N")
        problems.extend(find_other_pr_problems(page.decode("utf-8", "replace"), int(own_number), own_repo))
    not_run: list[str] = []
    ui_settings = read_install_ui_settings(install_config)
    if isinstance(ui_settings, str):
        not_run_text = "the screenshot and sandbox checks of a UI change"
        if isinstance(install_config, str):
            not_run_text += " and the naming check line"
        not_run.append(f"{not_run_text} ({ui_settings})")
        problems.extend(find_data_image_problems(page.decode("utf-8", "surrogateescape")))
    else:
        text = page.decode("utf-8", "surrogateescape")
        images = list_doc_images(text, Path(args.file).parent)
        problems.extend(find_change_problems(text, images, Path(args.repo), args.base, commit, *ui_settings))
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
