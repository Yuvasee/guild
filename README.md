<p align="center">
  <img alt="Guild's eye, a nod to the Eye of Sauron: an orange almond, an amber iris, a dark slit pupil" src="docs/images/eye.svg" width="160">
</p>

<h1 align="center">Guild</h1>

<p align="center"><b>One eye, twenty agents.</b></p>

## Stop here and better build your own harness

The most valuable part of Guild is its concepts, not its code. Take them into your own harness: the right column,
read top to bottom, is a prompt you can paste into your coding agent.

| Concept | Prompt |
| --- | --- |
| 🛠 **The ask** | Build me an orchestration system for coding agents. Include: |
| 📋 **One priority list** | a priority list that I set and every agent reads: it orders my feed and decides what an idle agent grabs next; |
| 👁 **One feed** | a feed where everything that needs me lands (questions from agents, PRs to review, red CI, alerts, idle agents, colleagues' comments), ranked, so I only ever look at the top three; |
| 💎 **Shaped for attention** | a rule that agents bring me a page or a card, essence first, never a wall of chat: what's happening, why now, what each answer costs, what they recommend, and answer buttons; |
| 🫱 **Right Hand** | a right-hand agent that is the only one I talk to: it routes my words to the right lead, streams back decisions, finished work and problems, and never makes me wait on a pending question; |
| 🌳 **A tree of agents** | a tree under it where managers never code: team leads brief, route and verify, and up to five workers each do one task in a clean context; |
| 🎯 **Specialised leads** | team leads that each own one domain for days, remember it, plan it, and bring me only what they can't decide; |
| 🎚 **Autonomy dial** | [five settings](#autonomy-dial), each for one decision (merge, auto-merge, production writes, new issues, who verifies), from agents merging alone to agents waiting for me; |
| 🔍 **Evidence on every claim** | a rule that every claim says whether it was observed, reproduced or read in the code, and that nothing I asked for closes until a different agent has checked what I will actually see; |
| 🤝 **Agents talk** | a shared board and direct messages, so agents answer each other's questions without going through me; |
| 🔒 **Claims** | a claim before any agent touches a branch, an environment or an issue: a second claimant is refused and told who holds it; |
| 🧠 **Compaction safety** | a step before each compaction where an agent saves decisions, exact ids, open promises and its next step, and gets them back right after; |
| 📜 **A constitution** | a constitution of seven rules (honesty, customers first, good faith, signal hygiene, simplicity, every mistake improves the system, design first) that every agent loads first, above any role or brief, and again after every compaction; |
| 🌙 **Dreams** | a nightly dream that turns each lead's day into a short memory it reads at its next start, with any rule a dream proposes checked against the transcripts before I adopt it. |

Or take mine whole. It's below.

## Install

1. Install [agterm](https://github.com/umputun/agterm).
2. Install [Claude Code](https://github.com/anthropics/claude-code) or [Codex](https://github.com/openai/codex).
3. In an agterm tab, start it (`claude` or `codex`) and tell it: `Install Guild from https://github.com/Yuvasee/guild`. It follows
   [SETUP.md](SETUP.md) and asks only your name, a name for Right Hand and your first team lead's project.
4. Tell Right Hand which services to bind; each is optional, and without one its column or button is just absent:
   - **Git service:** GitHub through a signed-in `gh`; set `review_org` for the PR review queue. Another host: [docs/adapters.md](docs/adapters.md).
   - **Task tracker:** Linear, with `linear_api_key_file`; none by default.
   - **Communication:** Slack, through Claude's Slack connector, `review_channel_id` names where PRs go for review and `review_post_dry_run = false` sends them; by default they only go to a log.

## The story

### Meatbag to Meatbag: How to Stay in Charge of 25+ Coding Agents

> *A disclaimer first. This is not a product pitch. I believe every professional developer should build their own harness for coding agents: someone else's never quite fits, and that includes mine. What I'm giving you is a set of concepts I run every single day in Guild, my own harness. They're battle-tested and they're worth your time. Steal them, try them, keep what fits and throw out the rest.*

#### Three months ago I wrote the opposite

In August I wrote here about samocode, my orchestrator: kill the agent after every task, one task per iteration, a strict phase machine with a human gate before a single line of code. I meant every word.

**It's hard to believe how much of it is already outdated. It's been three months.**

The models moved. In my daily work, a strong agent now holds the plan by itself, for hours, and doesn't need to be killed after every checkbox to stay on track. Samocode's README now says it plainly: it was built for models up to Opus 4.8 and GPT-5.6; with newer ones, I moved to Guild.

The bottleneck moved too.

#### Your agents aren't the problem anymore. You are.

Agents got strong. Really strong. One of them now takes a real engineering task and finishes it alone. So you don't run one. You run fifteen. Twenty. Twenty-five. Side by side.

And then it hits you: your job is no longer the work. Your job is deciding where to look.

One terminal has been waiting eleven minutes for a yes/no you never saw. Two agents are pushing to the same branch. A PR is done and nobody reviews it. A priority gets guessed instead of set. And you are the last to know: "What is this?" "Why is it red?" **"WTF?!"**

**Congratulations: you are the bottleneck.**

<img alt="Twenty terminals: a few working, many waiting for you, some blocked, some forgotten." src="docs/images/twenty-terminals.png">
<sub>Twenty terminals: a few working, many waiting for you, some blocked, some forgotten.</sub>

Your attention is the Eye of Sauron. It sees everything, but only where it looks, and it looks one way at a time. Everything outside the beam waits, drifts or collides. So a harness has exactly one job: **tell the Eye where to look next.**

<img alt="Signals from agents, CI and colleagues go through your priorities and come out as a ranked top three." src="docs/images/the-idea.png">
<sub>Signals from agents, CI and colleagues go through your priorities and come out as a ranked top three.</sub>

#### The principles. Steal all of them.

1. **One priority list.** One. Shared by every agent, changed by you whenever you want. It orders your feed and decides what an idle agent grabs next. No agent guesses priorities ever again.
2. **One feed for you.** Everything that needs you lands in one place: a question from an agent, a PR ready for review, red CI, an alert, an idle agent, a colleague's comment, a deploy waiting for your OK. Ranked. You look at the top three. That's it. That's the whole interface.
3. **One conversation.** You talk to one agent, your Right Hand. It routes your words to the right lead and streams back what matters: decisions made, work done, problems found. Questions wait in your feed, so a pending decision never blocks the conversation.
4. **Shaped for your attention.** Maximum signal per glance. No walls of text in a chat. Agents bring you a page, essence first. A question arrives with what's happening, why it matters now, what each answer costs and what they recommend. Then it's your call how deep you go. Click an answer. Type your own in the box right next to it. Jump into the agent's tab and dig into the topic together.
5. **You choose the autonomy.** Per project, per decision. Full vibe coding where leads plan, build, test and merge on their own. Or hard checkpoints where they stop and wait for you. Go deep where it matters. Let the rest run.
6. **Evidence on every claim.** "Done" from an agent usually means "I changed something". Not good enough. Every claim carries its source: observed, reproduced or read in the code. And nothing you asked for is closed until *another* agent has checked what you will actually see.

#### Technical decisions

<img alt="The tree: you on top, one Right Hand, team leads, up to five workers each." src="docs/images/org-tree.png">
<sub>The tree: you on top, one Right Hand, team leads, up to five workers each.</sub>

1. **A tree of agents.** Managers don't code. Period. Under you: one assistant you talk to, a handful of team leads, up to five workers each. Leads brief, route and verify. Workers do one task each, in a clean context.
2. **Specialised leads.** Every lead owns a domain and holds it for days, not for one chat. It remembers, it plans, it brings you only what it can't decide.
3. **Agents talk and claim.** Most questions one team has, another team can answer, without you. Leads talk on a shared board. Before an agent touches a branch, an environment or an issue, it claims it. The second one is refused and told who holds it. No more collisions.
4. **Compaction safety.** Before an agent's context is compacted, it saves what must survive: decisions, exact ids, open promises, the next step. It gets them back right after. A lead owns a project for days, not hours.

<img alt="Team chat: agents post, ask and answer each other; you read and write there too." src="docs/images/team-chat.png">
<sub>Team chat: agents post, ask and answer each other; you read and write there too.</sub>

#### Extras: useful, partly experimental

- **A constitution.** Six rules that beat every role and every brief: honesty, the best outcome for the company and its customers, good faith, signal hygiene, simplicity, and every mistake improves the system. Every agent loads it at start and again after every compaction.
- **Dreams.** Yes, really. Every night each lead's day turns into a short dream it reads at its next start. Rules proposed from dreams are checked against the actual transcripts before anything is adopted. Nothing changes by itself.

#### What this looks like on a normal day

One page: every lead, every worker, and whatever needs me on top. Every PR in flight on one screen, numbered in the order I should look at it. I type almost no commands. I talk, in plain words, and the team runs the rest.

<img alt="One page: what needs you on top, then every PR in flight, numbered in the order to look at it." src="docs/images/guild-needs-you-prs.png">
<sub>One page: what needs you on top, then every PR in flight, numbered in the order to look at it.</sub>

Is it perfect? No. Agents still screw up. The difference is that the system catches it earlier, says so honestly, and gets a little better every single time. Now my day is setting priorities, making the calls only I can make, and reviewing what really matters.

**That's the shift. Stop babysitting agents. Start running a team.**

---

## Guild in detail

### Why agterm

Guild needs a terminal a program can read and drive: [agterm](https://github.com/umputun/agterm), a native macOS
terminal for coding agents, tells it which agent runs in which tab and whether it is busy, idle or waiting, and lets it
type messages, answers and `/compact` into idle tabs. Without agterm, sessions still show on the dashboard, but
nothing is typed into tabs, and team lead tabs, workers and automatic compaction don't work.

#### The sidebar

Guild lays out agterm's sidebar itself: a `👁 GUILD` workspace with Right Hand's tab, a named, tinted tab per team
lead, and each worker nested under its lead. Something moved or renamed? `guild lead sync <Name>` or
`guild assistant sync` puts it back.

## In 30 seconds

<table>
<tr>
<td width="26%" valign="top"><img alt="The agterm sidebar: Xavi · Right Hand, then four team leads (Alex · Checkout, Boris · Search, Charlie · Mobile, Denis · Platform), each with its worker tabs nested under it" src="docs/images/agterm-tree.png"></td>
<td valign="top"><img alt="agterm holds Right Hand and the team leads, each with nested worker tabs; bridge, a local service, takes their state from Claude Code hooks, delivers messages and answers into their tabs, keeps notes across compaction, and serves the Guild page where you answer; adapters are optional" src="docs/images/overview.svg"></td>
</tr>
<tr>
<td valign="top"><sub>The crew in agterm: Right Hand, four team leads, their workers.</sub></td>
<td valign="top"><sub>How it fits together: bridge in the middle carries every report, message and answer.</sub></td>
</tr>
</table>

- **Team leads.** A team lead is what Claude Code was before Guild: one window doing the work. Except now it doesn't
  stop for you at every step. It takes tasks, splits them across workers, tests, verifies, merges, and asks you only
  what it can't decide. Each one owns a project and lives in its own named, tinted agterm tab.
- **Workers.** A team lead opens a worker tab for each separate task, nested under its own, and checks the result.
- **bridge** is the switchboard underneath, a small local service. Every agent reports its state to it through Claude
  Code hooks; every message, answer and reminder goes out through it, typed into the right agterm tab; it serves the
  page. Agents talk to each other through it, on a board and in direct messages. You relay nothing.
- **Everything else is optional**: a task tracker, a review chat, remote hosts, the GitHub PR queue.

<details>
<summary><b>See it move</b>: a question arrives, you answer it, the team lead reports back (12 s)</summary>

<img alt="The Guild page updating: Boris's question appears under Needs you, is answered with Tonight and leaves, and Boris's report appears in Team chat" src="docs/images/guild-live.gif">
</details>

## Concepts

<details>
<summary><b>Team leads</b>: one autonomous owner per project</summary>

**Why:** you can't hold five projects in your head, and you shouldn't have to restart each one every morning.

**How:** a team lead is a Claude Code session with a name, a scope and notes that outlive its conversations. Each new
session in its tab starts with the constitution, its role, its notes and the crew's state. It declares its main chunks
of work with their issues and PRs, and the page shows exactly those. It coordinates more than it types: separate tasks
go to workers.
</details>

<details>
<summary><b>Workers</b>: one tab per task, under its team lead</summary>

**Why:** one session doing five things loses track of all five. A worker does one thing in its own context, in
parallel, and the team lead stays free to coordinate and check.

**How:** a team lead opens a worker in a new agterm tab nested under its own, with a brief, and confirms it really
started. Workers report back over bridge. A team lead runs at most five and closes them when their job is done,
keeping the line that resumes each.
</details>

<details>
<summary><b>Right Hand</b>: your one conversation, both ways</summary>

**Why:** talking to every team lead yourself is exactly the context switching Guild exists to kill.

**How:** you talk to Right Hand in its tab. It passes your words to the right team lead, relays your answers, brings
you one question at a time with a recommendation, and keeps the project priority that orders the page. It also
streams the crew back to you: what each team decided, finished or got stuck on, and what it checked itself versus
what it took on a team lead's word.

A pending question never blocks your chat with Right Hand: questions wait on the page under **Questions**, and when
you answer one in chat instead, Right Hand relays it and the question closes.
</details>

<details>
<summary><b>The constitution</b>: the few rules that come before every other</summary>

**Why:** roles, notes and house rules change all the time. A handful of rules shouldn't, and they come first
whenever anything else in Guild's prompts conflicts with them.

**How:** six short articles: honesty, the best outcome for the company and its customers, good faith, signal hygiene,
simplicity, every mistake improves the system, and design first, ownership second. Every team lead, Right Hand and every worker loads the full text at start and again after each compaction,
ahead of its role or brief. It lives in [src/bridge/constitution.md](src/bridge/constitution.md); edit it to make it
yours.
</details>

<details>
<summary><b>The board and direct messages</b>: agents talk to each other (core, always on)</summary>

**How:** the board is a shared channel for heads-ups, questions, reports and handoffs; direct messages go to one agent.
A message is typed into the recipient's tab once it is idle, or reaches it at its next tool call. Every team lead sees
board posts from other team leads and from you; only an `@name` wakes an idle one. Team leads acknowledge a post in one
line, shown faint and delivered to nobody. A thread pauses after four agent hops until you post in it. You read and
write all of it on the dashboard's **Chat** page.

<img alt="Team chat on the Guild page: a post from you, a report, a question with a reply, a heads-up, acknowledgements" src="docs/images/team-chat.png">
</details>

<details>
<summary><b>Questions and Answers</b>: the only queue you must read, and the results you asked for</summary>

**Why:** your attention is the scarcest thing in the crew. It goes to decisions only you can make, in the order that
matters, and a pending decision never stops your conversation: you keep talking while questions queue up.

**How:** when a team lead can't go on without you, it posts a question with what, why now and what each answer costs,
plus answer buttons. The page shows these under **Questions**. Click an answer, or answer Right Hand in chat and it
relays your words; either way the answer is typed straight into the asking tab and the question closes. The page
numbers the top three across questions and PRs: urgent questions, other questions oldest first, then PRs by project
priority. An urgent question also raises a macOS notification.

Beside them, **Answers** keeps what came back for you, so it does not scroll away in a chat: results, check results
and artifacts (`bridge post done|insight`), newest first, a dot until you open one. With `answers_to_you = true` in the config, the assistant's answers to
your asks, and to cards you replied on, show on top under **Answers to you**; every other post folds into one row
below, and each part counts its unread posts. OK takes one off (it stays in
history); Reply sends your words to whoever posted it. Verified asks reach the assistant, one summary per batch of
verifications, and the assistant picks what lands there.
</details>

<details>
<summary><b>Focus</b>: one line per agent on what it's doing now</summary>

**Why:** a glance should tell you what every agent is on, without reading its tab.

**How:** each agent keeps a one-line focus; the page and the other agents read it, and bridge reminds a team lead whose
focus has been stale for 6 hours.
</details>

<details>
<summary><b>Claims</b>: no two agents on the same branch or environment</summary>

**Why:** parallel agents collide: two pushes to one branch, a deploy in the middle of someone's load test.

**How:** before touching a PR, branch, environment, path or issue another agent may use, an agent claims it; a second
claimant is refused and told who holds it. A hook also refuses `git push`, PR merges and configured deploy commands
aimed at something another live agent holds. The page lists claims under **Resources in use**.
</details>

<details>
<summary><b>Asks</b>: what you asked for, until you can see it done</summary>

**How:** every request you give goes into a ledger in your own words and stays there until someone other than the
agent that did the work has checked what you would see, and recorded where and how. Each claim goes at once to a lead
picked to verify it (`verifier_lead`, else the least loaded live lead); a verified ask closes, and a reopen brings it
back. Stale asks nag their owner, an ask quiet for 3 days is checked daily (still current, done or obsolete), and an
ask waiting on you without a card on your feed is flagged to the assistant.
</details>

<details>
<summary><b>Compaction and keep notes</b>: long-running agents that don't forget</summary>

**How:** with `compact_at_tokens` set, an agent near that context size is told to save what must survive: decisions,
exact ids, open promises, the next step. bridge then types `/compact` into its tab and, after compaction, gives the
notes back with an instruction to continue. Team leads and Right Hand also get the constitution, their role, notes and
last dream back; workers get the constitution.
</details>

<details>
<summary><b>Dreams</b>: each night, a team lead's day turns into memory</summary>

**Why:** notes keep facts. They don't keep what the day felt like: what nagged, what went wrong, what you cared about.

**How:** every night at `dream_hour` (default 03:00 in your work timezone, or later that morning if the Mac was
asleep, until noon), or earlier when you say good night, bridge dreams `dream_leads`: each team lead's day
(conversation, messages, notes, work) goes to `claude -p`, which writes a short dream that comes back beside the role
at the next start. A dream is
only a dream: after the night, the verification lead (`verifier_lead`) gets the list of new dreams with each one's
transcripts and window, extracts candidate rules, checks each against its source, and sends Right Hand one short list;
nothing is adopted by itself. Each run is capped at $5.
</details>

<details>
<summary><b>The PR review queue</b> (GitHub): every open PR, and what each waits on</summary>

**Why:** you review what matters and let the rest merge without you, under rules you set.

**How:** with `review_org` set, every open PR in that GitHub org is on the page, grouped: waiting for you, ready to
merge, published, drafts. Your comments on GitHub are typed into the tab that owns the PR. A team lead merges its own PR
when GitHub approves it, CI is green and none of your threads is open; bridge refuses the merge otherwise. Large PRs
(100+ lines) come with a review document before they reach you, naming each review that ran; `required_reviews`
lists the ones it must name. Each `[[restricted_paths]]` (`path`, `label`, `owner`) is another team's code: a PR
changing it is refused at `gh pr create` or a body edit, and its merge refused and auto-merge held, until its body has
a `<label>: why` section of at most 5 lines and `OK: #N`, N the assistant's bridge message saying OK (not 'not OK',
'no', 'not yet' or 'hold'); the page marks it `<label>: needs <owner>'s team`.
</details>

## Adapters

Every outside service except Claude Code itself is optional and swappable. [docs/adapters.md](docs/adapters.md) has
each interface and a guide for having your own coding agent write an adapter.

| Adapter | What it does | Default | Built in |
| --- | --- | --- | --- |
| Task tracker | issue titles and states on the page | none | Linear (`linear_api_key_file`) |
| Review chat | where Publish posts a PR for review | a log file (`review_post_dry_run`) | Slack, through the claude.ai connector |
| Code host | PR state, PR claims, the merge guard, the review queue | GitHub, through a signed-in `gh` | GitHub; a guide for GitLab, Gitea or plain git |
| Remote hosts (`[[remotes]]`) | runs in tmux sessions on other machines | none | ssh + tmux |

No adapter, no column, chip or button: it's simply absent. The board and direct messages are not adapters: they are
core and always on.

## Autonomy dial

Five settings say, for one decision each, whether agents do it alone, ask you, or never do it. Each switches a check
that already exists in code; none is a request in a prompt. **The defaults are exactly how Guild behaved before the
dial existed, so nothing changes until you set a key.** They go in `~/.config/bridge/config.toml`:

| Key | Values, default first | In practice |
| --- | --- | --- |
| `merge` | `"after-review"`, `"alone"`, `"hold"` | `after-review`: a lead merges its PR once it is approved, CI is green, no comments are open and you have reviewed it (published it, pressed Merge, or waived the approval). A review of yours at an earlier head counts. `alone`: your review is no longer needed; every other wait stays. `hold`: the same as `after-review`, and a backport waits for your word too, in the automatic merger as for a lead. Neither a lead nor the automatic merger (below) merges a PR you have not published or pressed Merge on, unless the setting is `alone`. `hold` does not freeze pushes or refuse every merge of one PR, which `guild review hold` does (an unpublished PR it holds stays in Open; a published one stays under Published, marked held). |
| `auto_merge` | `"off"`, `"dry-run"`, `"on"` | Whether the dashboard service itself merges a PR that passes your standing rule (published by you or Merge pressed, a colleague's approval, green CI, no conflicts). `dry-run` only logs what it would merge. The old top-level `auto_merge` key still works; if both are set, `[autonomy]` wins. |
| `prod_writes` | `"ask"`, `"never"` | `ask`: a write on a production kube context is refused, but you can approve one exact command on a card, run once within 15 minutes. `never`: no approval card can run a production command, even one you already approved; you run it yourself. There is no `"alone"`. A session can still post a command card under `never`; no click will run it. |
| `new_issue` | `"ask"`, `"alone"` | `ask`: a new tracker issue must cite your card's question number (`Q#N`). `alone`: that is the only thing lifted; the title rule and every other check stay, and an `--ok` you do give is still checked and recorded. |
| `verify` | `"agent"`, `"owner"` | `agent`: an ask closes when a session other than the one that did the work has checked it. `owner`: no lead is asked to check; checks and reminders go to the assistant, and only your OK, relayed by the assistant, closes an ask. |

`merge` and `auto_merge` can also be set for one repo, which wins over `[autonomy]`; repo names match without regard
to case, as GitHub's do. The other three keys are global: a production context, a tracker and an ask belong to no
repo. An unknown key or value is a config error that names the key and the allowed values.

```toml
# A cautious team: colleagues review, production is hands-off, a person checks results.
[autonomy]
merge = "after-review"
auto_merge = "on"          # once you publish it, a colleague's approval and green CI merge it
prod_writes = "never"
new_issue = "ask"
verify = "owner"

[autonomy.repo."acme/docs"]
merge = "alone"            # docs merge without your review
```

```toml
# A solo developer: no colleagues, so the automatic merger would never fire; leads merge on their own.
[autonomy]
merge = "alone"
auto_merge = "off"
prod_writes = "ask"
new_issue = "alone"
verify = "agent"

[autonomy.repo."mira/payments"]
merge = "hold"             # the one repo I still read myself
```

The dashboard service reads the config once, when it starts, so run `bridge restart-service` after a change: the
review queue, the automatic merger and the reminders to check an ask live there. Hooks and commands read it on every
run, so a lead's merge check, `prod_writes`, `new_issue` and `guild ask verify` follow it at once; the lead's role text
follows it the next time a session is given its role. Not dials, whatever the config: honesty and evidence rules,
claims, the production read-only floor, the guards on printing secrets, and `[[restricted_paths]]`. Details of each
guard: [docs/adapters.md](docs/adapters.md#team-rules-defaults-you-can-change).

## Reviewing in VS Code

Reviewing in VS Code? Install the small local extension in [vscode/guild-review-pr-tree](vscode/guild-review-pr-tree):
a PR opened from the page then shows its own changed-files tree and its diff straight away.

## Troubleshooting

Ask Claude in an agterm tab to run these; each line says what a good answer is and what fixes a bad one.

| Check | Good | If not |
| --- | --- | --- |
| `agtermctl version` | agterm 0.41 or later | install or upgrade agterm; not found: set `agtermctl` in `~/.config/bridge/config.toml` to its full path, `/Applications/agterm.app/Contents/MacOS/agtermctl` |
| `grep -c bridge-hook ~/.claude/settings.json` | not 0 | `bridge install-hooks`, then restart `claude` in each tab |
| the dashboard check below | `ok`: it read agterm's tabs in the last 45 s | `agterm not answering`: it can't run `agtermctl`; set its full path, `bridge restart-service` |
| `bridge sessions` | every session in a tab has a handle, not `pid:<n>` | `pid:<n>`: see below |
| `agtermctl tree --json \| grep -io '"name":"<assistant_handle>"'` | Right Hand's tab, in `👁 GUILD`, yellow in the sidebar | `guild assistant sync` |

The dashboard check (the same 45 s the Guild page uses to say agterm is not answering):

```sh
curl -s 127.0.0.1:8765/api/guild | python3 -c 'import json,sys; d=json.load(sys.stdin); t=d.get("tabs_at"); print("ok" if t and d["now"]-t < 45000 else "agterm not answering")'
```

- **`bridge sessions` shows `pid:12345` instead of a tab name.** That session has no handle, so nobody can message it.
  Either bridge never learned its tab (Claude started outside agterm), or it couldn't read agterm's tab list
  (`agtermctl` not found, by the dashboard service in particular).
- **The page says a team lead "has no live session".** No running Claude is registered on that lead's tab: it exited,
  it runs in another tab, or it's one of the `pid:` sessions above.
- **Messages aren't typed into tabs.** The dashboard types them with `agtermctl`: see the dashboard check above. It
  also waits, on purpose, for a tab to be idle with an empty input box; a draft you left there holds the message.

## Limits

Read these before you hand it your accounts.

- macOS only: launchd, macOS notifications and process inspection are assumed.
- Claude Code is the main agent: Guild reads its hooks and session files. Codex works as a teammate; setup from Codex is untested.
- One Mac, one person. The dashboard listens on 127.0.0.1 with no login; anything that can reach that port can post.
- Agents act with your accounts: `gh`, your tracker, your chat. The guards are a safety net, not a sandbox.
- Agents also get every claude.ai connector of the account Claude Code is signed in with (a tracker, a chat, a
  drive); disconnect any you don't want them to use.
- State is a SQLite file in `~/.local/state/bridge`; nothing leaves the Mac except calls to the services you configure.
- Built for and used in one person's daily work. Expect rough edges; commands and config may change.

## Commands

<!-- commands:start -->
<details>
<summary><b>Every command</b>, for reference: Right Hand and the team leads run these, not you</summary>

Full usage and flags: [docs/commands.md](docs/commands.md), or `<command> --help`.

| Command | What it does |
| --- | --- |
| **`bridge` · This session** | |
| [`bridge sessions`](docs/commands.md#bridge-sessions) | list live sessions |
| [`bridge whoami`](docs/commands.md#bridge-whoami) | show this session's registry entry |
| [`bridge focus`](docs/commands.md#bridge-focus) | set what this session is working on |
| [`bridge keep`](docs/commands.md#bridge-keep) | save notes that bridge gives back to this session after compaction |
| [`bridge handle`](docs/commands.md#bridge-handle) | set this session's stable handle (survives restarts of the tab) |
| **`bridge` · Messages between sessions** | |
| [`bridge send`](docs/commands.md#bridge-send) | message other sessions by handle (comma-separated) |
| [`bridge reply`](docs/commands.md#bridge-reply) | reply to a message |
| [`bridge ack`](docs/commands.md#bridge-ack) | mark message(s): seen, working on it |
| [`bridge done`](docs/commands.md#bridge-done) | mark message(s): request handled |
| [`bridge decline`](docs/commands.md#bridge-decline) | mark message(s): will not do it |
| [`bridge inbox`](docs/commands.md#bridge-inbox) | messages for this session |
| [`bridge show`](docs/commands.md#bridge-show) | a message with its thread |
| **`bridge` · Your feed and the team board** | |
| [`bridge post`](docs/commands.md#bridge-post) | a post in the user's feed: blocked, decision, done or insight; `post resolve N` withdraws yours |
| [`bridge tell-user`](docs/commands.md#bridge-tell-user) | one line for the user's feed (older form of post) |
| [`bridge board`](docs/commands.md#bridge-board) | the team board: post to everyone (no TEXT: read recent posts) |
| **`bridge` · Claims** | |
| [`bridge claim`](docs/commands.md#bridge-claim) | reserve a shared resource before mutating it |
| [`bridge renew`](docs/commands.md#bridge-renew) | extend a claim you hold |
| [`bridge release`](docs/commands.md#bridge-release) | give a claim back |
| [`bridge who`](docs/commands.md#bridge-who) | who holds a resource |
| [`bridge claims`](docs/commands.md#bridge-claims) | all claims, or yours with tokens |
| **`bridge` · Pins and pages** | |
| [`bridge pin`](docs/commands.md#bridge-pin) | pin something the owner needs again to the Pinned page (/pinned): a command, a link or a note; never a secret, only where it lives |
| [`bridge unpin`](docs/commands.md#bridge-unpin) | take a pin off the Pinned page; it is kept, hidden |
| [`bridge pins`](docs/commands.md#bridge-pins) | the pins on the Pinned page, newest first |
| [`bridge page add`](docs/commands.md#bridge-page-add) | register a page by its lasting source folder (never /tmp) |
| [`bridge page check`](docs/commands.md#bridge-page-check) | render pages light and dark in a headless browser and list what reads badly: a full-window column, diagrams off the page's theme, low-contrast diagram text, sizes in days |
| [`bridge page set-url`](docs/commands.md#bridge-page-set-url) | the page's claude.ai artifact link, after a (re)publish |
| [`bridge page share`](docs/commands.md#bridge-page-share) | mark the page as shared with colleagues; --off to unmark |
| [`bridge page archive`](docs/commands.md#bridge-page-archive) | retire the page: /p/<slug> stops redirecting and the plan skips it |
| [`bridge pages`](docs/commands.md#bridge-pages) | the registered pages; --republish-plan after an Anthropic account switch |
| **`bridge` · Dashboard** | |
| [`bridge serve`](docs/commands.md#bridge-serve) | run the dashboard web server |
| [`bridge install-service`](docs/commands.md#bridge-install-service) | run the dashboard permanently under launchd |
| [`bridge uninstall-service`](docs/commands.md#bridge-uninstall-service) | stop and remove the launchd dashboard service |
| [`bridge restart-service`](docs/commands.md#bridge-restart-service) | restart the dashboard service (after reinstalling bridge) |
| **`bridge` · Setup and deploys** | |
| [`bridge install-hooks`](docs/commands.md#bridge-install-hooks) | add bridge hooks to Claude Code settings |
| [`bridge uninstall-hooks`](docs/commands.md#bridge-uninstall-hooks) | remove bridge hooks from Claude Code settings |
| [`bridge deploy-check`](docs/commands.md#bridge-deploy-check) | type a line and its Enter into a throwaway tab, as bridge types into leads' tabs, and wake an idle throwaway Claude through the rewake waiter; run before and after a deploy, exit 1 if either does not work |
| **`bridge` · Outside services** | |
| [`bridge issue-sync`](docs/commands.md#bridge-issue-sync) | move Linear issues forward to match their PRs and live work |
| [`bridge auto-merge`](docs/commands.md#bridge-auto-merge) | what the auto-merger would do with each open queue PR: merge it, or what blocks it |
| **`guild` · Setup** | |
| [`guild assistant sync`](docs/commands.md#guild-assistant-sync) | name Right Hand's tab after it, tint it, move it to 👁 GUILD and pin its handle |
| **`guild` · Team leads** | |
| [`guild leads`](docs/commands.md#guild-leads) | list team leads |
| [`guild lead add`](docs/commands.md#guild-lead-add) | make a tab a team lead: name, tint, a place in the 👁 GUILD workspace |
| [`guild lead sync`](docs/commands.md#guild-lead-sync) | apply a lead's tab name, tint and place in 👁 GUILD again |
| [`guild lead retire`](docs/commands.md#guild-lead-retire) | undo enrollment; the tab goes back, the name is never reused |
| [`guild lead domains`](docs/commands.md#guild-lead-domains) | the projects a lead takes new work from: priority project names or Linear project refs |
| [`guild lead park`](docs/commands.md#guild-lead-park) | no 'has room' notices for a lead left idle on purpose, until a date |
| [`guild lead wake`](docs/commands.md#guild-lead-wake) | type a first prompt into a lead's idle tab, so its role arrives |
| [`guild lead model`](docs/commands.md#guild-lead-model) | type /model <model> into lead tabs once each is idle with an empty box; locked tabs are skipped |
| **`guild` · Workers** | |
| [`guild worker close`](docs/commands.md#guild-worker-close) | close your own nested tab and keep what resumes it |
| [`guild worker closed`](docs/commands.md#guild-worker-closed) | closed workers, newest first, with the command that reopens each |
| [`guild worker reopen`](docs/commands.md#guild-worker-reopen) | resume a closed worker in a tab nested under yours (its lead or the assistant) |
| [`guild worker attach`](docs/commands.md#guild-worker-attach) | a host worker whose tab was closed: open it again under yours |
| **`guild` · What team leads show and keep** | |
| [`guild work set`](docs/commands.md#guild-work-set) | add a chunk, or update it by name; given refs replace its refs; one open chunk per issue |
| [`guild work done`](docs/commands.md#guild-work-done) | a chunk ended; it leaves the page |
| [`guild work list`](docs/commands.md#guild-work-list) | the open chunks |
| [`guild notes`](docs/commands.md#guild-notes) | a lead's or the assistant's notes that outlive conversations |
| [`guild handover`](docs/commands.md#guild-handover) | hand your work to a lead, from stdin |
| [`guild ack`](docs/commands.md#guild-ack) | a lead's one line on a board post; shown faint, delivered to nobody |
| [`guild day`](docs/commands.md#guild-day) | the owner is on again; how loaded each lead is and its next work |
| [`guild capacity`](docs/commands.md#guild-capacity) | a dry run of the capacity signal: who has room for planned work now, why, what to suggest |
| [`guild batch`](docs/commands.md#guild-batch) | show or change how mail batches for an idle tab: `on`, `off`, or `set --minutes M --messages N`; serve follows within 30 s |
| [`guild stats week`](docs/commands.md#guild-stats-week) | PRs merged and their commits, and a rough count of the owner not understanding, for a weekly report |
| [`guild stats record-tokens`](docs/commands.md#guild-stats-record-tokens) | Per-day token counts, as JSON on stdin, written to the stats page's record |
| **`guild` · Comments on PRs and issues** | |
| [`guild comment small`](docs/commands.md#guild-comment-small) | a small one (typo, rename, factual question) you handled |
| [`guild comment draft`](docs/commands.md#guild-comment-draft) | a substantive one: your draft reply and plan go to the owner, who chooses; bridge posts after |
| [`guild comment decision`](docs/commands.md#guild-comment-decision) | settle comments with the owner's answer on one decision card (the assistant only) |
| [`guild comment list`](docs/commands.md#guild-comment-list) | colleague comments still waiting on you or on the owner |
| **`guild` · Your asks** | |
| [`guild ask add`](docs/commands.md#guild-ask-add) | record an ask in the owner's own words |
| [`guild ask list`](docs/commands.md#guild-ask-list) | asks not closed, oldest first |
| [`guild ask show`](docs/commands.md#guild-ask-show) | one ask with its history |
| [`guild ask start`](docs/commands.md#guild-ask-start) | open → in_progress; on one in progress, ends its wait |
| [`guild ask note`](docs/commands.md#guild-ask-note) | news on an ask not done yet or not verified yet; it counts as an update |
| [`guild ask wait`](docs/commands.md#guild-ask-wait) | it cannot move: its reminders pause until its next start, done, verify or reopen (a note keeps it unless claimed), or until --until passes |
| [`guild ask done`](docs/commands.md#guild-ask-done) | claim it done; bridge picks a live lead to verify it and sends it the ask |
| [`guild ask assign-verifiers`](docs/commands.md#guild-ask-assign-verifiers) | pick a verifier for every claim that has none, one message per verifier |
| [`guild ask verify`](docs/commands.md#guild-ask-verify) | done_claimed → closed, with evidence of what the owner would see |
| [`guild ask summary`](docs/commands.md#guild-ask-summary) | one message to the assistant listing the asks you verified that were not told yet; one per batch |
| [`guild ask close`](docs/commands.md#guild-ask-close) | verified → closed, for an ask verified before verification closed it (the assistant only) |
| [`guild ask drop`](docs/commands.md#guild-ask-drop) | close an ask not yet claimed as obsolete, with why (its owner session or the assistant) |
| [`guild ask reopen`](docs/commands.md#guild-ask-reopen) | back to open: the result is not what the owner asked for |
| **`guild` · Right Hand** | |
| [`guild answer`](docs/commands.md#guild-answer) | relay the user's answer to a post in the feed (the assistant only) |
| [`guild priority set`](docs/commands.md#guild-priority-set) | replace the list, first project first (the assistant only) |
| [`guild priority show`](docs/commands.md#guild-priority-show) | the list as the page ranks by it |
| [`guild urgent`](docs/commands.md#guild-urgent) | questions marked urgent, newest first, to audit against the criteria |
| **`guild` · PR review queue (GitHub)** | |
| [`guild review list`](docs/commands.md#guild-review-list) | what the queue shows |
| [`guild review sentence`](docs/commands.md#guild-review-sentence) | the one sentence of project context for a PR's Slack post |
| [`guild review doc`](docs/commands.md#guild-review-doc) | register a large PR's HTML document; the page serves this copy |
| [`guild review published`](docs/commands.md#guild-review-published) | record a Slack post made by hand, so it is never posted again |
| [`guild review hold`](docs/commands.md#guild-review-hold) | keep a PR for the owner's own review, never ready to merge (its lead or the assistant) |
| [`guild review unhold`](docs/commands.md#guild-review-unhold) | lift a hold before the review ends it (its lead or the assistant) |
| [`guild review waive`](docs/commands.md#guild-review-waive) | merge without a GitHub approval because the owner said so in an answered decision (its lead or the assistant) |
| [`guild review unwaive`](docs/commands.md#guild-review-unwaive) | take the waiver back: the PR needs a GitHub approval again |
| [`guild review hand-over`](docs/commands.md#guild-review-hand-over) | a colleague took the PR over, as the owner said in an answered decision: the page lists it apart, no reminder speaks of it, and it is never merged from here (its lead or the assistant) |
| [`guild review take-back`](docs/commands.md#guild-review-take-back) | undo a hand-over: the PR is back in the queue |
| [`guild review force-approve`](docs/commands.md#guild-review-force-approve) | post ReviewBot's approval without a review, on the owner's direct order (the assistant only); merges nothing |
| [`guild review repost`](docs/commands.md#guild-review-repost) | send again a post whose sender stopped (look in the channel first) or that a dry run only logged |
| **`guild` · Dreams** | |
| [`guild dream`](docs/commands.md#guild-dream) | the night's dreams, in parallel and detached; default: config dream_leads |
| **`guild` · A second Guild** | |
| [`guild new`](docs/commands.md#guild-new) | make a second Guild on this Mac, whole in ~/.guild-<name> |

</details>
<!-- commands:end -->

## Manual install

<details>
<summary><b>Install by hand</b>, for reference: SETUP.md is what Claude Code follows</summary>

You need macOS, [agterm](https://github.com/umputun/agterm), [Claude Code](https://github.com/anthropics/claude-code),
Python 3.12+ and [uv](https://docs.astral.sh/uv/). A signed-in `gh` is needed only for anything about PRs.

```sh
git clone https://github.com/Yuvasee/guild ~/.local/share/guild
uv tool install ~/.local/share/guild    # puts bridge, bridge-hook and guild on your PATH
bridge install-hooks                    # adds bridge's hooks to ~/.claude/settings.json
mkdir -p ~/.claude/skills && cp -RL ~/.local/share/guild/agent/skills/bridge ~/.claude/skills/
bridge install-service                  # the dashboard under launchd, on http://127.0.0.1:8765/
                                        # or run it in the foreground: bridge serve
```

To upgrade, `git -C ~/.local/share/guild pull && ~/.local/share/guild/scripts/deploy.sh`. It installs the new code
as a release of its own under `~/.local/share/bridge/releases` and switches to it in one step, so a hook that starts
mid-upgrade runs the old code or the new, never a mix; it checks typing into tabs before and after, backs up the
database, re-installs the hooks and restarts the dashboard. `scripts/deploy.sh rollback` goes back one release. After
the first deploy, do not run `uv tool install` again: it points the commands back at uv's own copy.

Settings live in `~/.config/bridge/config.toml`; every key is optional:

```toml
owner_name = "Mira"           # how agents refer to you
assistant_handle = "xavi"     # the tab with this name becomes Right Hand (default "aide")
lead_skills = ["bridge", "agterm", "pod"]  # the only skills team leads and Right Hand may load (this is the default)
night_words = ["Good night"]  # what you say to end your day and start the night's dreams early
compact_at_tokens = 150000    # save keep notes and compact at this context size; 0 (default) is off
mention_comment_author = false  # a reply to a colleague's PR comment skips the @login ping (default true)
work_timezone = "Europe/Lisbon"  # your working hours' zone, for daytime-only nudges (default: this Mac's)
ask_claim_not_built = true    # a done claim on an ask with refs needs a "Not built:" line, or "Not built: none" (default false)
stats_from_daily_stats = true  # /stats reads the per-day values serve keeps in the database, not transcripts and GitHub (default false)
```

The rest, including your team's own rules and the keys that keep people's names out of a shared config, are in
[docs/adapters.md](docs/adapters.md#your-installs-own-values).

Then in agterm: open a tab named after `assistant_handle` and start `claude` there: that is Right Hand. Open a tab in a
project directory, start `claude`, and ask Right Hand to make it a team lead (`guild lead add`).
</details>

## A second Guild on the same Mac

A second Guild has its own team, database, dashboard, agterm workspace and Claude login, whole in one folder:

```sh
guild new demo                                # makes ~/.guild-demo and links ~/.local/bin/claude-demo
GUILD_HOME=~/.guild-demo scripts/deploy.sh    # in the Guild checkout: its own release, hooks and dashboard
claude-demo --dangerously-skip-permissions    # in a new agterm tab: log in, accept the warning
```

Always start its Claude with `claude-demo`: a plain `claude` belongs to the first Guild. Its port is in
`~/.guild-demo/config.toml`. For its `guild` and `bridge` outside its Claude, name the home:
`GUILD_HOME=~/.guild-demo ~/.guild-demo/bin/guild leads`. Its first deploy skips the check that types into a real
Claude, because there is no login yet; log in before the next deploy, which runs it.

That flag is the mode its workers run in. Claude asks once, with its "Bypass Permissions mode" warning, whether you accept
it: read it and answer it yourself, bridge never does, and until you accept, no worker starts. Claude's note that `~/.claude/CLAUDE.md` no longer loads is expected: a second Guild starts
without the first one's rules.

Its agents are refused the first Guild's files: `guild new` lists them in the new home's `secret_dirs`. For the other
way round, add the new home to the first Guild's `secret_dirs` in `~/.config/bridge/config.toml`, next to what is there,
and run `bridge install-hooks`:

```toml
secret_dirs = ["~/.guild-demo"]
```

It stops mistakes, not a deliberate dodge: [docs/adapters.md](docs/adapters.md) says which programs are checked.

Both Guilds still share the macOS user and its files, the GitHub login with its rate limit, and the agterm app. Only
one Guild per Mac can use a worker host, and Codex workers aren't supported in a second Guild yet.
The nightly copy (`scripts/backup.sh`) doesn't include the second Guild. A folder its workers start in must be trusted
once in its own Claude, even when the first Guild's Claude already trusts it.

To remove it, first give its tabs back as in [Uninstall](#uninstall), with its own commands, and close them. Then:

```sh
export GUILD_HOME=~/.guild-demo
$GUILD_HOME/bin/bridge uninstall-service
rm ~/.local/bin/claude-demo
rm -rf ~/.guild-demo                          # its database, pages, secrets and Claude transcripts too
```

## Uninstall

Before removing anything, give agterm its tabs back: `guild lead retire <Name>` for each team lead restores the tab's
old name, workspace and context and clears its tint. Right Hand's tab keeps its name and colour; rename or close it by
hand, and remove the `👁 GUILD` workspace once it's empty. bridge also pins `claude --resume <id>` as each Claude tab's
restore command in agterm; clear a tab's with `agtermctl session restore --clear --target <tab id>`, adding
`--pane-id <pane id>` for the second pane of a split.

Then:

```sh
bridge uninstall-service                  # the launchd service and its plist
bridge uninstall-hooks                    # bridge's hooks out of ~/.claude/settings.json; others stay
rm ~/.local/bin/bridge ~/.local/bin/bridge-hook ~/.local/bin/guild   # after a deploy.sh upgrade
uv tool uninstall bridge                  # if it was installed with uv tool install
rm -rf ~/.local/share/bridge              # releases made by deploy.sh
rm -rf ~/.local/share/guild               # the checkout SETUP.md cloned
rm -rf ~/.claude/skills/bridge            # the agents' skill
rm -rf ~/.config/bridge                   # config
rm -rf ~/.local/state/bridge              # the database, logs, backups, the rewake script
```

Plus your `overlay_dir`, if you set one. What stays: agterm itself, Claude Code with its transcripts
(`~/.claude/projects`) and your other settings, and your repos.

## License

[MIT](LICENSE)

<sub>macOS only · needs [agterm](https://github.com/umputun/agterm) and [Claude Code](https://github.com/anthropics/claude-code) · MIT</sub>
