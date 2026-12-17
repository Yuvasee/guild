# The review doc

One HTML page per code PR that lets the owner understand it on the first read. This file is the whole spec; other
texts point here.

**When:** a code PR of 100 or more lines (docs, images, lockfiles and generated files left out), or of any size that
adds a service, contract, queue or chart. Register it with `guild review doc <pr> <file.html>`, and again after each
update. A smaller PR gets no doc: its PR description carries the first screen (below).

**Reader:** the owner, tired, often on a phone. They read the first screen, How it works and What else could break,
and open the rest only to check something. If the first screen does not tell them who the PR is for and what to do, the doc failed.

## The order

| # | Section (`h2`) | Shown | Holds |
|---|---|---|---|
| 1 | First screen, no heading | visible | Four labelled lines, and a fifth only for a real question, at most 170 words (a small table not counted) |
| 2 | How it works | visible | Only when a diagram shows the change: before and after |
| 3 | What else could break | visible | At most 3 bullets: who notices what. The rest in one fold |
| 4 | How to test | visible | What a person does and sees in the product UI, numbered |
| 5 | Sandbox | visible | Link, what to do, what you should see |
| 6 | Where to look | visible | Files in reading order, one row each |
| 7 | Fields, Root cause, Rollout, … | folded | Only the parts this PR needs (list below) |
| 8 | Checks | folded | Tests, Reviews, Verified, with evidence marks |

Leave out a section or a label that has nothing to say. Never write "Nothing to decide", "None", "N/A", "Nothing
here", "No changes" or the like: the checker refuses a line or section that opens with them. The doc is for a person:
every line carries something.

## 1. The first screen

Four lines under the title, before any `h2`, and a fifth only when it has something to say. Each starts with its
bold label.

- **For:** who uses the result, by name or role, and when. Name the people if you know them ("Dana and Lee, our
  support engineers"). If no person uses it directly, say so: "No one directly. Internal part of the export job,
  used by the weekly report."
- **Problem today:** one concrete case of what goes wrong or is missing, with its evidence mark.
- **After:** what they do and see after this PR. Use labels from the screen, a command and its real output, or a
  number. Not a description of the code.
- **You decide:** only when there is a real question or a specific thing to check. It comes after After. Write the
  question, each answer as what would happen, then your pick and why, or the one thing to check and who can best
  judge it: "You decide: check that it only runs locally. Dana can best judge the metrics." A product call (what a
  user sees or does) is never decided by an agent: quote the owner or give the id of their answer. With nothing to
  ask, leave the line out.
- **Size and risk:** `Lines changed: <n> production · <n> tests`, then one line on what could break. Count lines
  added plus removed, as `git diff --numstat` gives them. Tests are files under `test`, `tests`, `__tests__`,
  `e2e`, `__snapshots__` or named as tests. Generated and vendored files, added or deleted, are left out.
  Everything else counts as production.

If you cannot fill **For** or **After** in one plain sentence, the PR probably does two things or is too big. Tell
your lead before writing more doc.

A UI PR puts one screenshot of the changed screen right under the first-screen lines: today and after, when both exist.

## 2. How it works

When a diagram shows the change, it is a visible section right after the first screen. Show before and after, side
by side or one above the other. Text in the diagram is 14 px or larger. The prose detail stays in one fold under
it. A change with no diagram gets no How it works.

## 3. What else could break

The reviewer's hardest question, so it stays visible. At most 3 visible bullets. Each is one short sentence: who
notices what, in user-visible terms. No service lists in the visible part. Other callers, readers, jobs and
versions, with how each is handled and a mark, go in one fold under the bullets. Cover both sides of a contract:
who writes it and who reads it, including installs still on an older version. A PR that adds a model, helper or
concept has one line `Reuse:` naming the closest existing one, and whether it was reused or why not. It sits in the
fold.

## 4. How to test: the human path

Only what a person does and sees in the product UI. Numbered steps from the start URL. Each step says what to do,
then `→` what the screen shows.

- Name what the screen shows, in quotes, exactly as labelled: a button, tab, icon or tooltip. Never a word of
  your own.
- No commands, scripts or code blocks. You run technical checks yourself and report them under Checks, Verified.
- A change with nothing to click has no How to test.
- Walk it yourself as that person, from the start URL, and put the screenshots in the doc.
- A UI PR built from a designer's screens shows hers and ours side by side, at the same width and data, and lists
  every difference with who agreed to it.

## 5. Sandbox

Left out when the sandbox cannot be used. Otherwise a visible line with its link (`pr-<n>.sandbox.<domain>`), what
to do there and what you should see. For the logins, link the dashboard's sandbox card: the page path
`/reviews/<owner>/<repo>/<n>/sandbox` on the bridge dashboard. Never a user name with a password, never a password
in the HTML: the checker refuses it. A PR with 100 or more changed UI lines needs a live sandbox; open the link
yourself before registering.

## 6. Where to look

The files in reading order. One row per file: its full path from the repo root as the row's first `<code>`, then
what to check there. The local worktree path goes in a paragraph above the rows, not in a row. Past the main files,
the rest may go in one plain fold.

## 7. Details: folded, only when needed

Each is its own `h2` whose body is one `<details>`. The summary line starts with the point and stands alone. Use
only what this PR needs, in this order.

- **Fields:** only when the PR changes a contract that something outside the PR reads: an API, an event, a stored
  record, a config key. One card per model, one chip per changed field: what it is, who writes it, who reads it,
  limits, a realistic invented example. Flag a field nobody reads. A test fixture, an in-memory class or a local
  file format gets no Fields. Its fold is open by default (`<details open>`).
- **Root cause:** for a bug fix. The symptom, the cause, and the before reproduced on unpatched code.
- **Rollout:** only for infra, an enabling flag or a migration. Order, rollback, what to watch. An ordinary PR
  (sandbox, then merge) has none.
- **How this will be used:** for a PR that only enables something (off by default, an opt-in value, one step of
  a plan). The plan's steps marked built or not built, what switches it on, who decides, what happens if never.
- **Decisions:** technical choices you made, marked `decided` and `technical`, each with the option you dropped.

## 8. Checks: folded

`<h2>Checks</h2><details><summary>…</summary>…</details>`. The summary line is the verdict, and it names any
failure, open finding or unverified part. Inside, three parts:

- **Tests:** what they cover, one line per group. What no test covers.
- **Reviews:** each review that ran (Codex, Claude, others) with its counts. One line per finding that
  changed code or is still open: `fixed in <commit>` or `deferred: <reason>, <issue>`. Rejected ones in a plain
  fold, one line each with the reason. The required reviews must be named.
- **Verified:** what ran live and what it showed, each with a mark. What was not verified, why, and who would
  notice and when. Then three lines: `blind reader: right in round <n>`, `fact check: passed`,
  `naming check: passed` with the renames made, or `naming check: <n> open:` and the names left as they are, each
  with why.

### Evidence marks

Every reason the PR exists, and every claim that something works or fails, carries one mark:

- `OBSERVED`: it happened to a real user or system. Name the log, data or report.
- `REPRODUCED`: we made it happen. Say on which commit and how.
- `FROM CODE`: read from source or docs, not seen running.

Never write "users hit" unless it was observed. If nothing was observed, say who would hit it and when. Markup:
`<span class="mark observed">observed</span>`, also `reproduced` and `from-code`.

## Writing

- **Short sentences.** One idea each, about 15 words, 25 at most. No parentheses inside a sentence. Lead with the
  point.
- **Names from the screen or the code.** Never a synonym or a word of your own: "potential issue", not
  "suggestion". Explain an internal name once per section with a term:
  `<abbr title="plain words: what it is and where it lives">name</abbr>`. Key terms the owner needs to decide are
  explained in the sentence itself.
- **The code as it is.** No history: no earlier versions, no dropped approaches, no process notes, no other PR
  numbers outside one `<footer>` line.
- **Informs, does not sell.** No "robust" or "seamless". Numbers with units. Sizes in kLOC, never days.
- **Folding is for length, never for hiding.** A risk, an open decision or a failed check shows in a visible line.

## Before you register: two readers and the checker

1. **Fact check.** A fresh subagent gets the doc and the diff and marks each factual sentence FROM CODE or wrong.
   Fix the wrong ones first.
2. **Naming check,** once per PR head that adds or renames names. A fresh subagent gets the diff and lists only the
   names that fail: the codebase already has a term for it, the name is not plain common English, or no new term
   is needed. Rename what fails.
3. **Blind reader.** A fresh subagent gets the brief below and the doc's HTML. Nothing else: no diff, no PR, no
   chat. If answers 1–3 miss what you meant, rewrite the first screen and run one new reader. Not more than two
   rounds. If round two also misses, tell your lead: the PR may need splitting.
4. **The checker.** `python3 ~/.claude/skills/bridge/review_doc_check.py <doc> --repo <checkout> --base <base> --pr
   <owner/repo#N>`. `guild review doc` runs it too and refuses what it refuses.

### Blind reader brief

Give this text, then the doc, to a fresh subagent:

> You are the engineering lead. You know the product, the team by first name, our stack and our services. You have not seen this code, this PR or any chat about it. You are tired and
> read on a phone. Read only the first screen and What else could break, then answer in four short lines:
> 1. Who is this PR for, and when do they use it?
> 2. What changes for them?
> 3. What am I asked to decide or check?
> 4. Which words did you not understand?
> Answer from the text only. Do not guess what the author meant.

The author compares answers 1–3 with what they meant: a wrong or vague answer means a new round. Each word in 4 gets
explained in the text or replaced; that needs no new round.

## The PR description

The description opens with the same first-screen lines, in Markdown, for a colleague with no context. GitHub strips
`<abbr>`: define a term as `<ins title="one line">term</ins>`. An enabling PR keeps a visible `How this will be
used` section right after them: the merge check looks for it. Everything else goes below, folded in `<details>`.

## The file

One self-contained HTML file. In `<head>`: `<meta name="pr-head" content="<full sha>">`; bridge marks the doc
stale once the code moves past it. No styles for `h2`, `h3`, links, terms, marks or folds: the Guild viewer styles
them. Light and dark both readable. Diagrams as inline SVG or Mermaid, with text 14 px or larger.

## Examples

Invented cases. Each "before" is what the owner did not understand.

### 1. The first screen (a report comparison tool)

Before: the top opened with the mechanism and never said who it was for.

After:

> **For:** Dana and Lee, our support engineers, when they change a report builder setting. An example is how many
> orders a group needs before it shows.
> **Problem today:** They change a setting and see fewer groups. They cannot tell whether the builder missed a
> group, or found it and hid it.
> **After:** One local command takes two settings files, A and B. It builds reports from the same invented orders
> with A, B, A, B. The repeat shows how much results vary by chance. It prints one table with a column per run:
> group found yes yes yes yes, group shown yes no yes no. Setting B finds the group but hides it.
> **Size and risk:** Lines changed: 771 production · 486 tests. All new local test tools. Customer reports and
> default settings stay the same.

A first draft of this After said only "Found 1 1 1 1, Shown 1 0 1 0". The blind reader asked what the columns
were, why twice, and hidden from whom. Name every number you show.

### 2. A How to test step

Before: "Open an order → the history link appears." Nothing on the screen is called that.

After: "Open an order → the ↗ icon shows right of its title. Hover it → tooltip "View history"."

### 3. A Fields card

Before: a card for each field of a local test file. Nothing outside the PR reads it, so: no Fields fold at all.

After, for a real contract (`MeResponse.features`):

> **+ New `refund_reasons`**: whether the account has refund reasons turned on.
> Who writes: the API, on every `GET /me`, from the account's `refunds.reasons_enabled` setting in the settings
> service. Who reads: the Orders page, to show or hide the Reason column.
> Limits: boolean, always present, `false` when the setting is off or cannot be read.
> Example: `"refund_reasons": false`

Card markup:

```html
<h2>Fields</h2><details open><summary>One new field the web app reads to hide a column</summary>
<section class="fields"><details class="fields-group" open><summary><code>MeResponse.features</code></summary>
  <details class="field" data-status="new"><summary><code>refund_reasons</code> whether refund reasons are on</summary>
    <dl><dt>What it is</dt><dd>…</dd><dt>Who writes, who reads</dt><dd>…</dd><dt>Limits</dt><dd>…</dd>
      <dt>Example</dt><dd><code>false</code></dd></dl></details></details></section></details>
```
