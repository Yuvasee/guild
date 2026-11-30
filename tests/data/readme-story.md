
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

