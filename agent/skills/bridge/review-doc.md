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
| 1 | First screen, no heading | visible | Four labelled lines, a fifth only when the reader has something to do, at most 170 words (a small table not counted). For a UI change, the before and after screenshots right under it |
| 2 | How it works | visible | Right after the first screen, when a diagram shows the change: always Before and After, for a flow and for the architecture, then a few short lines |
| 3 | What else could break | visible | At most 3 bullets: who notices what. The rest in one fold |
| 4 | How to test | visible | What a person does and sees in the product UI, numbered, each step with `→` what you see |
| 4a | Design | visible | Only when screens change: each state, ours beside the design's, and the differences |
| 4b | Sandbox | visible | Only when it can be used: link, what to do, what you should see |
| 5 | Checks | visible | One short list, at most 6 items: what passed, what ran live, what is still missing |
| 6 | Where to look | folded | Files in reading order, one row each |
| 7 | Fields | folded | Only when a contract changes |
| 8 | Questions for you | visible, last | Only for a real question: each with its context, picture, options and your pick |

Every doc also has one visible line, outside any fold: **Best place, ignoring ownership:** where the change belongs,
whose area that is and, if the PR is not there, why not and when it will be. It opens How it works, or follows the first
screen, and does not count toward its 170 words. The checker refuses a doc without it.

Rollout only for infra, an enabling flag or a migration. Decisions only for an open
technical choice; a settled choice gets no section.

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
- **You decide:** only when there is a real question or a specific thing to check. It comes after After. A question
  is never asked here, before its context. Write only "You decide: one question, at the end of this page." and ask it
  under Questions for you. A thing to check stays here, with who can best judge it: "You decide: check that it only
  runs locally. Dana can best judge the metrics." With nothing to ask, leave the line out.
- **Size and risk:** `Lines changed: <n> production · <n> tests`, then one line on what could break. Count lines
  added plus removed, as `git diff --numstat` gives them. Tests are files under `test`, `tests`, `__tests__`,
  `e2e`, `__snapshots__` or named as tests. Generated and vendored files, added or deleted, are left out.
  Everything else counts as production.

If you cannot fill **For** or **After** in one plain sentence, the PR probably does two things or is too big. Tell
your lead before writing more doc.

Any PR whose result shows in the UI carries two screenshots right under the first screen, visible: how the screen
looked before and how it looks after. Show a result in the UI with screenshots, not with words. The checker refuses a
UI change with fewer than two visible screenshots.

## 2. How it works

When a diagram shows the change, it is a visible section, the first `h2`, right after the first screen. Show before
and after, side by side or one above the other. Text in the diagram is 14 px or larger. Under it at most a few short
lines; longer detail stays in one fold. A change with no diagram gets no How it works.

**Architecture diagram:** when the PR adds or changes a data flow, or touches two or more services or stores, the
diagram shows the whole path in two pictures, Before above After. A change inside one service gets none.

- Both pictures have the same boxes in the same places, so the difference is seen at once. A part that is not there
  yet leaves its place empty in Before.
- Before shows only what exists on the base branch, all grey. One red mark with a few words shows where the problem
  happens.
- After carries the colours and the numbered steps below.
- Boxes, left to right: who calls, the services, their databases and stores. Arrows show what moves, each with a one
  or two word label: read, write, +1.
- Colour says what this PR does to a part: green is new, amber is changed, grey is as before. A new refusal is a red
  dashed arrow back to the caller with its code, such as 429. A legend at the top of After names them.
- The service that changes shows its new steps inside its box, numbered in the order they run.
- One line under After says who is not affected.
- Read every box and arrow from the code, not from memory. Look at the rendered picture in light and dark, and at
  390 px wide: no text cut, no arrow through a label.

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
- No commands, scripts or code blocks. You run technical checks yourself and report them under Checks.
- A change with nothing to click has no How to test.
- Walk it yourself as that person, from the start URL, and put the screenshots in the doc.

## Design

For a PR that changes screens. A visible `h2`. List the states first: closed, opened, before and after each action,
after a reload, empty, error. Per state one `<figure>` with two pictures, ours and the design's, at the same width and
data, and a caption naming the state. Then `Differences:` with each difference, its reason and who agreed to it. A
difference left out is a miss. Without a design, one line: `No design: <why>`. The checker refuses a doc without this
section where the install turned that on (`review_design_section`).

## PR doc video

Only when the config sets `review_doc_video_since`: the PR is not ready for the owner until its doc plays a short video
of the change, from inside the page: `<video controls src="data:video/mp4;base64,…">`. A file beside the doc or a link
does not count, and the whole page stays under 2 MB. Add it last and register again. A doc that must have none is
registered with `--no-video "<reason>"`; the owner sees the reason on the PR's row.

## Sandbox

Left out when the sandbox cannot be used. Otherwise a visible line with its link (`pr-<n>.sandbox.<domain>`), what
to do there and what you should see, after How to test. For the logins, link the dashboard's sandbox card: the page
path `/reviews/<owner>/<repo>/<n>/sandbox` on the bridge dashboard. Never a user name with a password, never a
password in the HTML: the checker refuses it. A PR with 100 or more changed UI lines needs a live sandbox; open the
link yourself before registering.

## 5. Checks

A visible `h2` holding one short list of the key facts, at most 6 top-level items (sub-bullets are free) and no `h3`: what passed, what ran live and
what it showed, and what is still missing. A failed or missing check is a visible item, never folded. Each item
carries its evidence mark. No history and no narration of how a check was done. Name each review that ran
(Codex, Claude, others) with its open findings, as `fixed in <commit>` or `deferred: <reason>, <issue>`.

## 6. Where to look

A fold whose summary line says what is inside. In it the worktree path in a paragraph, then one row per file: its
full path from the repo root as the row's first `<code>`, then what to check there. Past the main files, the rest
may go in a second fold.

## 7. Details: folded, only when needed

Each is its own `h2` whose body is one `<details>`. The summary line starts with the point and stands alone. Use
only what this PR needs, after Where to look, in this order.

- **Fields:** only when the PR changes a contract that something outside the PR reads: an API, an event, a stored
  record, a config key. One card per model, one chip per changed field: what it is, who writes it, who reads it,
  limits, a realistic invented example. Flag a field nobody reads. A test fixture, an in-memory class or a local
  file format gets no Fields. Its fold is open by default (`<details open>`). One group per entity (model) the PR
  creates or changes. Each group first explains the entity, then its fields as changes to it: a `<dl class="entity">`
  right inside the group with exactly four labels, "What it is" (for the user, plain words), "Where it lives"
  (screen, service or store), "Who creates or edits it", "How it relates" (to other entities). Registration refuses
  a group without it.
- **Root cause:** for a bug fix. The symptom, the cause, and the before reproduced on unpatched code.
- **Rollout:** only for infra, an enabling flag or a migration. Order, rollback, what to watch.
- **How this will be used:** for a PR that only enables something (off by default, an opt-in value, one step of
  a plan). The plan's steps marked built or not built, what switches it on, who decides, what happens if never.
- **What history told us:** optional, a few lines, only when a file's git history changed a decision in this PR:
  which file, which earlier commit or PR, what it changed. Leave it out when the history changed nothing.
- **Decisions:** only an open technical choice, marked `technical`, with the options.

### Questions for you

The last `h2`, visible, one `h3` per question; only Changes since the last review may follow it. Each stands alone, so nobody has to look back: the context in two or
three sentences, a picture when a screen or a flow is meant, each option as what would happen, then your pick and why.
A product call (what a user sees or does) is never decided by an agent: ask it here, or quote the owner or give the id
of their answer.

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

## Before you register: the fact check and the checker

1. **Fact check.** A fresh subagent gets the doc and the diff and marks each factual sentence FROM CODE or wrong.
   Fix the wrong ones first.
2. **The checker.** `python3 ~/.claude/skills/bridge/review_doc_check.py <doc> --repo <checkout> --base <base> --pr
   <owner/repo#N>`. `guild review doc` runs it too and refuses what it refuses.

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

A first draft of this After said only "Found 1 1 1 1, Shown 1 0 1 0". Nobody could tell what the columns were, why
twice, or hidden from whom. Name every number you show.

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
<section class="fields"><details class="fields-group" open>
  <summary><span class="fields-group-name">Account features</span> <code>MeResponse.features</code>
    <span class="fields-group-line">The switches the web app reads once after sign-in.</span></summary>
  <dl class="entity"><dt>What it is</dt><dd>The list of optional parts of the product that are on for this account.</dd>
    <dt>Where it lives</dt><dd>Returned by <code>GET /me</code>; read by the Orders page.</dd>
    <dt>Who creates or edits it</dt><dd>The API builds it on every request from the account's settings.</dd>
    <dt>How it relates</dt><dd>One per account; each switch mirrors a setting in the settings service.</dd></dl>
  <div class="fields-list">
    <details class="field" data-status="new"><summary><code class="field-name">refund_reasons</code>
      <span class="field-gist">whether refund reasons are on</span></summary>
      <dl><dt>What it is</dt><dd>…</dd><dt>Who writes, who reads</dt><dd>…</dd><dt>Limits</dt><dd>…</dd>
        <dt>Example</dt><dd><code>false</code></dd></dl></details>
  </div></details></section></details>
```
