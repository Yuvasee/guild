# The review doc

One HTML page per code PR that lets the owner understand it on the first read. This file is the whole spec. Worker
briefs, lead roles and overlays point here and repeat nothing.

**When:** a code PR of 100 or more lines (docs, images, lockfiles and generated files left out), or of any size that
adds a service, contract, queue or chart. Register it with `guild review doc <pr> <file.html>`, and again after each
update. A smaller PR gets no doc: its PR description carries the first screen (below).

**Reader:** the owner, tired, often on a phone. They read the first screen and What else could break. They open the rest
only to check something. If the first screen does not tell him who the PR is for and what to do, the doc failed,
however correct the rest is.

## The order

| # | Section (`h2`) | Shown | Holds |
|---|---|---|---|
| 1 | First screen, no heading | visible | Five labelled lines, at most 170 words (a small table not counted) |
| 2 | What else could break | visible | Each other caller, reader or version touched, with what happens |
| 3 | How to test | visible | The human path, as numbered steps with screen labels |
| 4 | Sandbox | visible | Link, which login, what data is seeded |
| 5 | Where to look | visible | Files in reading order, one row each |
| 6 | Fields, How it works, … | folded | Only the parts this PR needs (list below) |
| 7 | Checks | folded | Tests, Reviews, Verified, with evidence marks |

Leave out a section that does not apply: no "Nothing here" stubs. How to test and Sandbox apply when the repo has
a PR sandbox or the change can be clicked or run by hand. A command-line tool gets How to test with the command and
its real output, and no Sandbox.

## 1. The first screen

Five lines under the title, before any `h2`. Each starts with its bold label.

- **For:** who uses the result, by name or role, and when. Name the people if you know them ("Dana and Lee, our
  support engineers"). If no person uses it directly, say so: "No one directly. Internal part of the export job,
  used by the weekly report."
- **Problem today:** one concrete case of what goes wrong or is missing, with its evidence mark.
- **After:** what they do and see after this PR. Use labels from the screen, a command and its real output, or a
  number. Not a description of the code.
- **You decide:** the question, each answer as what would happen, then your pick and why. If nothing needs
  deciding, say what to check and who can best judge it: "Nothing to decide. Check that it only runs locally. Dana
  can best judge the metrics." A product call (what a user sees or does) is never decided by an agent: quote the
  owner or give the id of their answer.
- **Size and risk:** `Lines changed: <n> production · <n> tests`, then one line on what could break. Count lines
  added plus removed, as `git diff --numstat` gives them. Tests are files under `test`, `tests`, `__tests__`,
  `e2e`, `__snapshots__` or named as tests. Generated and vendored files, added or deleted, are left out.
  Everything else counts as production.

If you cannot fill **For** or **After** in one plain sentence, the PR probably does two things or is too big. Tell
your lead before writing more doc.

A UI PR puts one screenshot of the changed screen right under the five lines: today and after, when both exist.

## 2. What else could break

The reviewer's hardest question, so it stays visible. One bullet per other caller, reader, job or version the change
touches: what happens to it and how it is handled, with a mark. Cover both sides of a contract: who writes it and who
reads it, including installs still on an older version. A PR that adds a model, helper or concept has one line
`Reuse:` naming the closest existing one, and whether it was reused or why not.

## 3. How to test: the human path

Numbered steps a person follows by hand. Start from a URL or a command. Each step says what to do, then `→` what
the screen or terminal shows.

- Name what the screen shows, in quotes, exactly as labelled: a button, tab, icon or tooltip. Never a word of
  your own.
- Walk it yourself before the doc goes to the owner: fresh login, from the start URL, as that person, with no
  direct links or seeded shortcuts they would not have. Put the screenshots in the doc. A component test, an API
  call or a deep link does not count.
- A UI PR built from a designer's screens shows hers and ours side by side, at the same width and data, and lists
  every difference with who agreed to it.

## 4. Sandbox

When the PR has a live sandbox, a visible line with its link (`pr-<n>.sandbox.<domain>`), the login role to use
and the seeded data to click through. The Guild page builds the sandbox card from this link, the CI comment's
logins and your How to test steps. Never paste a password into the doc. A PR with 100 or more changed UI lines needs
a live sandbox. Open the link yourself before registering.

## 5. Where to look

The files in reading order. One row per file: its full path from the repo root as the row's first `<code>`, then
what to check there. The local worktree path goes in a paragraph above the rows, not in a row. Past the main files,
the rest may go in one plain fold.

## 6. Details: folded, only when needed

Each is its own `h2` whose body is one `<details>`. The summary line starts with the point and stands alone. Use
only what this PR needs, in this order.

- **Fields:** only when the PR changes a contract that something outside the PR reads: an API, an event, a stored
  record, a config key. One card per model, one chip per changed field: what it is, who writes it, who reads it,
  limits, a realistic invented example. Flag a field nobody reads. A test fixture, an in-memory class or a local
  file format gets no Fields. Its fold is open by default (`<details open>`).
- **How it works:** the mechanism, one diagram if it helps.
- **Root cause:** for a bug fix. The symptom, the cause, and the before reproduced on unpatched code.
- **Rollout:** for infra, an enabling flag or a migration. Order, rollback, what to watch.
- **How this will be used:** for a PR that only enables something (off by default, an opt-in value, one step of
  a plan). The plan's steps marked built or not built, what switches it on, who decides, what happens if never.
- **Decisions:** technical choices you made, marked `decided` and `technical`, each with the option you dropped.

## 7. Checks: folded

`<h2>Checks</h2><details><summary>…</summary>…</details>`. The summary line is the verdict, and it names any
failure, open finding or unverified part. When everything passed, one line is enough: The owner reads this block only
when something failed. Inside, three parts:

- **Tests:** what they cover, one line per group. What no test covers.
- **Reviews:** each review that ran (Codex, Claude, others) with its counts. One line per finding that
  changed code or is still open: `fixed in <commit>` or `deferred: <reason>, <issue>`. Rejected ones in a plain
  fold, one line each with the reason. Bridge keeps the PR out of the owner's queue until the required reviews are named.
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

1. **Fact check.** A fresh subagent gets the doc and the diff. It marks each factual sentence FROM CODE or wrong.
   Fix the wrong ones first. Agents often describe changes the code does not have.
2. **Naming check,** once per PR head that adds or renames names. A fresh subagent gets the diff and lists only the
   names that fail: the codebase already has a term for it, the name is not plain common English, or no new term
   is needed. Rename what fails.
3. **Blind reader.** A fresh subagent gets the brief below and the doc's HTML. Nothing else: no diff, no PR, no
   chat. If answers 1–3 miss what you meant, rewrite the first screen and run one new reader. Not more than two
   rounds. If round two also misses, tell your lead: the PR may need splitting.
4. **The checker.** `python3 ~/.claude/skills/bridge/review_doc_check.py <doc> --repo <checkout> --base <base>`.
   `guild review doc` runs it too and refuses what it refuses.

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

The description opens with the same five lines, in Markdown, for a colleague with no context. GitHub strips
`<abbr>`: define a term as `<ins title="one line">term</ins>`. An enabling PR keeps a visible `How this will be
used` section right after them: the merge check looks for it. Everything else goes below, folded in `<details>`.

## The file

One self-contained HTML file. In `<head>`: `<meta name="pr-head" content="<full sha>">`; bridge marks the doc
stale once the code moves past it. No styles for `h2`, `h3`, links, terms, marks or folds: the Guild viewer styles
them. Light and dark both readable. Diagrams as inline SVG or Mermaid, with text 14 px or larger.

## Examples

Invented cases. Each "before" is what the owner did not understand.

### 1. The first screen (a report comparison tool)

Before. The top opened with the mechanism, and the user story had a faceless actor. No line said who it was for.
The owner: "I read it and I don't understand it." Three minutes later: "It's a tool for our support engineers,
right?"

> Our report builder groups orders by refund reason and decides whether to show each group. […] An engineer is
> considering raising the minimum group size from three orders to four.

After:

> **For:** Dana and Lee, our support engineers, when they change a report builder setting. An example is how many
> orders a group needs before it shows.
> **Problem today:** They change a setting and see fewer groups. They cannot tell whether the builder missed a
> group, or found it and hid it.
> **After:** One local command takes two settings files, A and B. It builds reports from the same invented orders
> with A, B, A, B. The repeat shows how much results vary by chance. It prints one table with a column per run:
> group found yes yes yes yes, group shown yes no yes no. Setting B finds the group but hides it.
> **You decide:** Nothing to decide. Check that it runs only on a laptop and touches no customer data. Dana can
> best judge the numbers.
> **Size and risk:** Lines changed: 771 production · 486 tests. All new local test tools. Customer reports and
> default settings stay the same.

A first draft of this After said only "Found 1 1 1 1, Shown 1 0 1 0". The blind reader asked what the columns
were, why twice, and hidden from whom. Name every number you show.

### 2. A How to test step

Before: "Open an order → the history link appears." The owner asked what the history link is. Nothing on the screen
is called that.

After: "Open an order → the ↗ icon shows right of its title. Hover it → tooltip "View history"."

### 3. A Fields card

Before: a card for each field of a local test file, such as `Message.role`, "What it is: Speaker. Why: The
author identifies the speaker. The loader preserves it for the run." Nothing outside the PR reads this file, so
the card tells the owner nothing they need. After: no Fields fold at all.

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
