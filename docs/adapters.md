# Adapters

Guild's core is the dashboard, the lead board, direct messages between sessions, claims and context compaction.
They need only Claude Code and agterm, and they are always on. Everything that talks to an outside service is an
adapter, picked in `~/.config/bridge/config.toml`:

| Adapter | Config key | Default | Built in |
|---|---|---|---|
| Task tracker | `linear_api_key_file` | none | Linear |
| Review chat | `review_channel_id` | none; with `review_post_dry_run` (the default) posts go to a log | Slack, through the claude.ai connector |
| Code host | (GitHub) | on when `gh` is signed in | GitHub |
| Remote hosts | `[[remotes]]` | none | ssh + tmux |

Each one is optional: without it, its column, chip or button is just absent.

## Task tracker

The tracker turns an issue key that sessions mention (`ABC-12`) into a title, a state, a link and the PRs linked to
the issue. The page shows them next to each lead's work, and bridge flags an issue that is still open after every
PR linked to it has merged.

- **Finding refs is bridge's job.** It reads keys of the form `PREFIX-NUMBER` from prompts, branch names, board posts
  and `guild work set`. `issue_prefixes = ["ABC", "OPS"]` limits them to your projects; empty takes any
  `[A-Z][A-Z0-9]+-\d+` that is not an obvious acronym. A Linear URL with `/issue/KEY` in it counts too. Refs are
  stored as `issue:ABC-12`.
- **Links are config.** `issue_url = "https://linear.app/acme/issue/{key}"` makes every key on the page a link.
- **Linear is the one tracker built in:**

  ```toml
  linear_api_key_file = "~/.secrets/linear-api-key"   # a personal API key; read-only is enough unless issue sync runs
  ```

  Bridge reads each watched issue's title, state, assignee and GitHub attachments (its linked PRs) through Linear's
  GraphQL API, from the dashboard service, in batches. Without the key file, issue columns stay empty.
- **Issue sync** (`bridge issue-sync`, also run by the dashboard service) moves a Linear issue forward when its PRs
  and the work on it say it has moved. It runs only with `review_org`, `review_author` and `issue_prefixes` set, and
  needs a key that may write. `grooming_states` names the states it never moves an issue out of; the lead is told once
  instead. `ready_states` names the states the grooming bot leaves an issue in once its grooming is done: such an
  issue of a project one lead owns (its domains) goes to In Progress with no work on it yet when its last state change
  is the `grooming_bot`'s move into it out of a grooming state, made in the last `ready_handoff_days` (2 by default),
  unless it is assigned to someone else or was set back by hand after an earlier move, and that lead is told once. An
  issue that waits in a ready state from older grooming, or that a person put there, stays. With `grooming_bot` and
  `grooming_questions_re` set, it also reads the newest comments of each issue it holds in grooming: when the newest
  word is that bot's comment asking questions, the issue's lead (no lead: the assistant) is told once, and once more
  if the comment is still unanswered two hours later.

### Another tracker

Porting is a job for your coding agent with this in hand: `fetch_issues` in `src/bridge/enrich.py` takes refs and
returns one `IssueStatus` per ref (title, state, `state_type` as one of `triage`, `backlog`, `unstarted`, `started`,
`completed`, `canceled`, assignee, url, linked PRs and whether that list is complete) or an error string. Replace it
with your tracker's API and keep the shape; the page, the stale-issue flag and the review queue read only that shape.
Issue sync writes back to Linear and stays off for another tracker until it is ported too.

## Review chat

Only the owner's PR review queue posts to a chat: pressing Publish on a PR posts `<PR link> - <description>`, plus
` - direct` and the colleagues picked in the form. Nothing else goes outside, and sessions never post there
themselves. The lead board and direct messages between sessions are separate, and always on.

```toml
review_channel_id = "C0123456789"         # the Slack channel of review posts
review_channel_name = "#reviews"          # how texts name it
review_post_dry_run = false               # true (the default) writes review-posts.log in the state dir and posts nothing
```

A second Guild on the same Mac, one started with `GUILD_HOME` set, reads its token from `$GUILD_HOME/secrets/slack`.
Two Guilds on one Mac cannot both have a `worker_host` yet: the port its workers call back on is fixed.

Posts go through the Slack connector of claude.ai (`claude -p` with only the send tool). Bridge also reads the
channel back, with a token in `~/.secrets/slack` or else through the connector: a post with a PR's link, by anyone,
marks the PR published. `review_mention_people` (in the people file, below) maps names to Slack member ids.

To post somewhere else, `send_to_slack` in `src/bridge/review_post.py` is the function to replace: it gets the text
and returns posted, failed or a link.

## Code host: GitHub

GitHub is built in, through the `gh` CLI and its sign-in. Without it, everything except the items below still runs.

What is GitHub-specific:

- **PR state on the page** (`enrich.py`, `fetch_prs`): one `gh api graphql` query for title, state, checks, review
  decision, mergeability and head branch of every PR sessions mention.
- **PR refs** (`refs.py`): `github.com/owner/repo/pull/N` URLs, `owner/repo#N`, and `PR #N` in a repo whose
  `origin` is on GitHub; a lone `#N` is not a PR, as bridge messages and asks are numbered the same way.
- **Claims on PRs** (`claims.py`): `pr:owner/repo#N` and its head branch are one resource, resolved with
  `gh pr view` / `gh pr list`.
- **The push and merge guard** (`guard.py`): reads `git push`, `gh pr merge`, `gh pr close` and `gh api …/merge`
  commands, and asks GitHub whether a PR may merge. `gh stack merge <number>` (the gh-stack extension) is judged as a
  merge of each open PR it takes, read from `repos/<owner>/<repo>/stacks`; a wait for a PR below in the same merge
  is no reason to refuse. Refused too: a merge with no number, a stack that cannot be read, and one where some PRs are
  in the review queue and another open one is not.
- **The owner's review queue** (`review_github.py`, `reviews.py`, `review_worktree.py`), off unless `review_org`
  is set: a GraphQL search of the org's open PRs, REST reads of comments and review threads, and review worktrees
  cloned with `gh`'s token.

Adapting to GitLab, Gitea, Bitbucket or plain git is a job for your agent with this list in hand:

1. **PR refs:** add the host's merge-request URL and `group/project!N` forms to `refs.py`, keeping the `pr:` prefix
   so the rest of bridge needs no change.
2. **PR state:** replace `fetch_prs` with the host's API (GitLab: `glab api graphql` or REST
   `/projects/:id/merge_requests/:iid`; Gitea: `/repos/{owner}/{repo}/pulls/{index}`), filling the same `PrStatus`
   fields; fields the host lacks stay `None`.
3. **Claims and the guard:** map `glab mr merge` / `tea pr merge` next to `gh pr merge` in `guard.py`, and resolve
   head branches in `claims.py` with the same CLI.
4. **The review queue** is the largest piece; leave `review_org` empty until it is ported.

With **plain git** and no host, leave `gh` signed out: branch claims (`branch:`), the push guard for claimed
branches, the board, the feed and compaction all work; PR columns stay empty.

## Status watchers

```toml
[[watchers]]
path = "~/.local/state/nightly-backup/status.json"
name = "Backup"
```

A job of yours (cron, launchd, a CI poller) rewrites a small JSON file after each run, and the page shows it. Bridge
only reads the file:

```json
{"status": "ok", "last_run_utc": "2026-01-01T03:00:00Z", "name": "Backup", "summary": "12 GB, 4 min",
 "detail": "optional longer text", "stale_after_min": 1500}
```

`status` is `ok` or `failed`; a run older than `stale_after_min` shows as stale, and a missing or unreadable file
says so. The page's header has one Guild Health dot (green: all ok; amber: a run failed; red: a watcher is stale,
missing or unreadable) whose pop-over lists every watcher; a watcher gets its own chip only while it is not ok.

Set `watcher_alert_to = "<handle>"` and a watcher that leaves ok (failed, stale, missing or unreadable) is told to that
session once, by bridge; still not ok after `watcher_escalate_after_min` (default 60), the assistant hears it once too,
and everyone told hears when it is back to ok. Empty, the default, tells nobody. A `[[watchers]]` entry with `alert_to = "<handle>"`
sends that watcher's alerts there instead; when that handle is the assistant, there is no separate escalation. Times in these lines are UTC, written
"MM-DD HH:MMZ". bridge runs its checks in 30-second rounds; when gaps of over 2 minutes between rounds (the Mac asleep)
add up to 2 minutes or more inside the not-ok span, a line ends "This Mac was asleep N of those M min.", so a host that
reads unreachable from a sleeping Mac is not blamed for it.

A failure whose end is known ahead, such as a usage limit with a reset time, may carry `"known_until":
"2026-01-01T11:00:00Z"` (UTC; a bad value is ignored). Until then the alert goes out once, ending "Expected back by
<UTC time>Z", the assistant is not told, and failing again with the same summary after a short ok (which still says
back to ok once) is the same outage, not a new alert. Still failing after it, the usual escalation follows.

A failed status with `"needs_owner": true` is also a Needs-you card on the page, with its summary, for as long as
the file reads so: for what only the owner's hands can fix, such as a login.

`worker_host_watcher = "<watcher name>"` names the watcher of `worker_host`'s Claude: while it reads failed,
`guild worker` starts the worker on this Mac and says why. Stale or missing, the worker goes to the host as usual.

A worker on this Mac starts only in a folder Claude Code already trusts, since Claude would otherwise wait at its
"Is this a project you trust?" dialog. Set `worker_trust_roots = ["~/projects"]` and a folder under one of them that is
not trusted yet is marked trusted at launch, as answering the dialog would; anywhere else `guild worker` refuses it
and says how to trust it. Empty, the default, marks nothing.

A lead whose own tab runs Codex CLI can have Codex workers too: `worker_codex_homes = { reviewer = "~/.codex-workers" }`
names a Codex home with its own `codex login` and bridge's hooks (`bridge install-codex-hooks <home>`). While that lead
runs Codex, `guild worker` starts Codex there, on this Mac, at `--model`'s effort (opus high, sonnet medium, haiku low);
until the home has a login it refuses and prints the login command. A lead back on Claude gets Claude workers again.
`guild worker --engine claude|codex` overrides that for one worker: `claude` gives a Codex lead a Claude worker at `--model`; `codex`
refuses where no Codex home is configured for the lead or its tab runs Claude. The launch line and the brief name the engine.
`guild worker --deny <rule>` adds a Claude Code deny rule for that one worker, on top of `worker_denied_tools`; repeat it
for more. A brief that says "no subagents" or "no tests" is then enforced, not only written. `guild worker reopen`
keeps the rules. A compaction cannot drop them: Claude reads them once, when it starts. A Codex worker refuses the flag.
Rules seen to work on Claude Code 2.1.340:

| Rule | Denies | Still runs |
|---|---|---|
| `Agent` | the Agent tool: subagents | |
| `Bash(pytest:*)` | `pytest …`, `cd x && pytest …`, `echo hi; pytest …` | `python -m pytest` |
| `Bash(uv run pytest:*)` | `uv run pytest …` | |
| `Bash(scripts/host-suite.sh:*)` | `scripts/host-suite.sh …` | `./scripts/host-suite.sh …`, `bash scripts/host-suite.sh …` |

`codex_usage_homes = ["~/.codex"]` adds a line to `guild day`: the account's Codex limits as its newest rollout in those
homes recorded them.

When this Mac's load average is over `heavy_job_load_per_core` (default 3) times its core count, an agent's shell
command that runs a whole-project check or build here (pytest with no test file, node id or -k; pyright, mypy or tsc on
the project; npm, pnpm or yarn test or build; uv sync; docker build; make with no target or test/build; cargo or go
test) gets a note before it runs: the load, and the one line to run it on `worker_host` instead, detached. It is never
refused. Each note is a line in slow.log, `load note: <handle> <job> at load <n>`. 0 turns the note off.

On a Mac with `worker_host` set, at any load, the guard refuses a parallel pytest (`-n`, `--numprocesses`, also in
`PYTEST_ADDOPTS`, other than `-n 0`), one whose selectors are not all test files or node ids (none, `-k` alone, a
directory or a glob), and `make test`, in any repo, under `uv run`, any `python -m` and the usual wrappers in any order;
a command handed to ssh is not one. The refusal names `scripts/host-suite.sh <commit>` for a checkout that has it and
the detached host run for any other; a script given to `bash -c` (or `sh`, `zsh`, `dash`) is read the same way.
`GUILD_TESTS_ON_MAC=1` in the session's environment, which a session cannot set for itself, lets it run here; on the
command it does not.

`prod_aws_profiles = ["prod", "*-prod"]` (fnmatch patterns) names production AWS profiles (`--profile`,
`AWS_PROFILE`) for the rule list's `context = "prod"` entries in `src/bridge/command_rules.toml`, such as two aws writes
chained in one command; empty, the default, marks none.

`rerun_failed_refusals = { "acme/widgets" = "Rerun the whole run: ..." }` maps a repo to a refusal message. The
guard then refuses `gh run rerun --failed`, `--job` or `-j` there with that message. Use it for a repo whose CI must
always rerun whole. The repo is read in `gh`'s order: `-R`, then `GH_REPO`, then the checkout's only GitHub remote
after any `cd`. A `-R $NAME` reads a `NAME=` set earlier in the same command. Repo names match in any case. When the
repo cannot be told, the rerun passes:

- a checkout with two GitHub remotes;
- a command that names `GH_HOST`;
- a command without `-R` that names `GH_REPO`, `GIT_DIR` or `GIT_WORK_TREE`, for example `export GH_REPO=...`;
- on the Mac, a session that sets `GH_HOST`, or `GIT_DIR` or `GIT_WORK_TREE` with no `-R`. A worker host does not send
  its session's environment.

A rerun inside `bash -c` or `ssh` is not read at all. Empty, the default, refuses nothing.

`secret_dirs = ["~/vault"]` names directories of secret files. The guard refuses a shell command that prints a file
in one, under rule R1j: cat, less, more, head, tail, sed, awk, cut, xxd, od, strings, base64 and sqlite3 with the file as
an argument or on stdin, and grep or rg unless -c, -l, -q (grep also -L) or a long form of them keeps lines out, also
inside `sh -c`. `~`, `$HOME` and a relative path after `cd` are resolved; on a worker host `~` is the host's home.
ls, stat, wc -c, `test -f`, `source` and `set -a` pass. On this Mac it also refuses the Read tool on such a file and
the Grep tool printing lines from one; a worker host's Read and Grep are not checked. It is a list of printing
programs, not an allow list: other programs (jq, sort, diff), a recursive search of a parent directory, a symlinked
path, `cat<file` with no space, a `cd` inside a subshell and, on a worker host, a command that names no secret
directory but runs inside one are not seen. Each
directory's last name joins the shell gate at `bridge install-hooks`, so run it again after a change. Empty, the
default, refuses nothing.

bridge hides the test logins in a PR sandbox's comment from agents. `scripts/sandbox-logins-env.sh <owner/repo> <PR>
<file>` writes them to a private file and prints only their names; put it on `PATH` on the Mac and on each worker host.

`prod_kube_contexts = ["acme-prod", "*-production"]` names production kube contexts (fnmatch patterns): there the
guard lets kubectl and helm only read there (kubectl get, describe, logs, top, explain, api-resources, api-versions,
version, cluster-info, auth can-i, diff, events, wait; helm list, status, history, get, show, template, search, version,
diff) and refuses every other verb, for every session on this Mac and on worker hosts. A write whose context the shell
fills in ($CTX) is refused too. Empty, the default, marks
no context as production. `prod_kube_writable_namespaces = ["staging", "pr-*"]` (fnmatch patterns) lets writes there
pass when the command names its namespace literally (`-n staging`, `--namespace=pr-12`), it matches, and the
command is a deploy: `kubectl apply -f` without `--prune`, `kubectl delete pod <names>`, `kubectl rollout
restart|undo|status`, `scale` or `set image|env|resources` on deployments, statefulsets or daemonsets (`.apps` the only
group), or `helm upgrade|install|rollback`. With no namespace, `-A`, any word the shell fills in (`$`, a backtick), `--raw`, `-k` or
any other verb or kind, it is still refused. A manifest file or chart is not read, so a cluster-wide object inside one
is not seen. For one other write, an agent posts a card with
the exact command (`bridge post decision "…" --command "<exact command>"`), whose options are then Run it and Don't
run; the owner's own click on Run it lets the session that asked for it run that whole text (spaces normalised)
once, within 15 minutes, if no other check refuses it. A lead or the assistant who cards another session's draft
passes it on: the draft that carried the same command leads back to the asker. An answer the assistant relays gives no such waiver, and no other rule is ever
waived. With `prod_writes = "never"` in `[autonomy]` no card waives a production write, even one already approved,
and the refusal says the owner runs it themselves. Whatever the config, the guard also refuses printing secret values (kubectl get secret
-o json, yaml, jsonpath, go-template, custom-columns), logging Claude out or touching its keychain entry, typing
/logout into a tab, `aws iam simulate-*`, and a kubectl apply, kubectl create secret, helm upgrade or install chained
with other steps.

## Team rules: defaults you can change

Some rules are a way of working rather than a mechanism. They ship as defaults, written into the lead role and the
bridge skill:

| Rule | Default | Where |
|---|---|---|
| Large PRs name their reviews before the owner's queue | a review doc at 100+ lines with a Checks list; no review is required by name | `required_reviews` and `review_bot_name` in config, the `brief-reviews` and `lead-reviews` texts (below), `REVIEW_LARGE_LOC` in `src/bridge/review_worktree.py` |
| How a large PR's review doc looks | sections, folds, provenance marks | `agent/skills/bridge/review-doc.md` |
| What agents write on GitHub, and their replies on the tracker, start with a prefix (a PR description, a tracker description or an issue's first comment does not); none names an internal session | `🤖 Claude:`; leads' names and the words worker, lead, Guild, bridge | `CLAUDE_PREFIX` in `src/bridge/agent_prefix.py`, `INTERNAL_WORDS` in `src/bridge/leads.py` |
| A new tracker issue cites the owner's card (`Q#N` in its description, `--ok Q#N` on `guild linear create`) | asked | `new_issue = "alone"` in `[autonomy]` lifts it, unless `linear_require_status_and_basis` is on; every other check stays |
| An ask closes when a session other than the one that claimed it has verified it | `agent` | `verify = "owner"` in `[autonomy]`: only the assistant, relaying the owner's OK, verifies |
| Tab, workspace and worker names are in English | non-ASCII letters are refused | `is_english_name` in `src/bridge/registry.py` |

Bridge tells agents' comments from the owner's on a shared GitHub account by that prefix, so keep one if agents post
under your account.

## Your install's own values

Everything that differs between teams comes from your config, a folder of house texts and a people file, so the code
stays the same for everyone. Every key is optional.

```toml
work_timezone = "Europe/Lisbon"           # working hours (09-19) for daytime-only nudges; default: this Mac's zone
work_days = [0, 1, 2, 3, 4]               # Monday is 0 (the default)
review_bot_name = "ReviewBot"             # your review bot as people name it; its approval counts
required_reviews = ["Codex"]              # reviews a large PR's doc must name before it reaches you
publish_answer_words = ["Publish"]        # first words of a card's answer that count as your Publish (the default)
no_issue_repos = ["owner/tool"]           # repos whose PRs carry no issue id; the lead role and worker rules say so
doc_format_trial_prs = ["org/app#7"]      # review docs on trial of a new format: registered without the format rules
review_bot_ssh = "reviewbot-host"         # ssh host where gh is logged in as the bot, for `guild review force-approve`
review_stall_status = "reviewbot/stall"   # the commit status your bot sets red when it stalls; empty watches none
linear_require_project = true      # refuse a new Linear issue, or a gh pr create, with no project (default false)
linear_require_status_and_basis = true # refuse a new Linear issue in Triage, with no status or no "Basis: Q#N" line (default false)
wake_fellow_workers = true         # a worker's mail to another worker of the same lead wakes its idle tab, as a --request always does (default false)
pr_issue_in_title_or_branch = true # a PR's issue key counts only in its title or branch, not its body (default false)
review_gate_reminders = true       # a gate holding a ready PR is told to its owner again after 4 h, then daily; a missing description line alone, every 2 h and to its lead after 4 h (default false)
review_gate_list = true            # one list a day to the assistant of every gate open over 24 h, and of PRs waiting 24 h on a re-review (default false)
review_doc_video_since = "2026-01-31T09:00:00Z"  # a PR whose review doc was first registered from this time on is not ready for you until the doc has a video inside the page, or `guild review doc --no-video "<reason>"` says why not; a smaller PR with no doc is not held, but its first doc brings it under this too. Set a time after this version is installed (default empty: off)
review_digest_rereview = true      # the review digest also lists approved PRs still waiting on a colleague to re-review (default false)
backports_after_main = true  # a PR onto a backport branch is opened and merged only after the PRs it copies are in the default branch, and with a line 'Backport order: Q#N' naming your answered decision about those PRs (default false)
stack_parent_merged_notice = true  # when a PR others are stacked on merges, their owner is told once to merge its base into them (default false)
review_stale_drafts = true         # a draft GitHub saw no change to for 7 days is told once to its lead (default false)
issue_stale_list = true            # the daily list also names your In Progress issues with no PR, no change for 7 days (default false)
ask_stale_list = true              # the daily list also names asks with no note or state change for 3 days (default false)
host_script_check = true           # a worker host sends the guard the shell scripts a command runs, to refuse one that pushes, merges, closes or contains 🤖 (default false)
ask_spot_check = false             # the daily sample of asks leads verified, for the assistant to check again (default true)
issue_no_project_recheck_minutes = 10     # ask Linear this soon again for a PR's issue seen with no project (0: six hours)
review_owner_label = "owner-reviewed"     # label put on a PR once you press Publish; agents may not set it; empty is off
review_ignored_posts = ["1700000000.000100"]  # Slack ts of review-channel posts that publish nothing (a digest)
agent_prefix_from_ms = 1700000000000      # when agents began prefixing GitHub posts; older unprefixed ones stay unclear
host_worker_disabled_plugins = ["example@plugins"]  # plugins host workers run without, besides the defaults
worker_denied_mcp_servers = ["claude.ai Gmail"]  # MCP servers no worker may use, local or on a host
worker_denied_tools = ["Artifact"]            # tools no worker may use, wherever it starts
grooming_states = ["Grooming"]            # tracker states issue sync never moves an issue out of
ready_states = ["Todo"]                   # where grooming leaves a finished issue; a lead's project's go to In Progress
ready_handoff_days = 2                    # how recent the grooming bot's hand-off must be to start the issue
grooming_bot = "groomer"                  # the tracker user that asks grooming questions in comments
grooming_questions_re = '^(\d+) open questions?'  # start of its asking comment; group 1 counts them
review_generated_files = ["api-client.ts"]  # left out of a PR's line count, besides lockfiles
review_python_paths = ["lib/python"]      # extra Python roots for review worktrees' editor and services
dashboard_port = 8765                     # the dashboard's port, also in the page links agents get (the default)
guild_workspace = "👁 GUILD"              # the agterm workspace of the leads' tabs (the default)
pages_dir = "~/pages"                     # where published pages' sources live (the default)
disk_folders = ["~/code/worktrees"]       # measured hourly; Right Hand hears when the disk runs low
spend_file = "~/.guild/spend.json"        # token spend written by your own job; the page's Spend this week block (empty: hidden)
overlay_dir = "~/.config/bridge/house"    # your house texts, below
host_sync_dirs = ["~/.claude/skills/slides"]  # more folders each deploy copies to worker hosts, with subfolders
people_dir = "~/.config/bridge/people"    # your people file, below
lead_tool_calls_without_worker = 60       # a lead is told once at this many tool calls since `guild worker` accepted a start or reopen (0: off)
ask_autoclose_decision = "Q#12"           # your decision that verified asks close, cited when they do
verifier_lead = "dana"                    # verifies claims first (empty: the least loaded live lead) and gets new dreams
auto_merge = "off"                        # off (the default), dry-run or on: merge queue PRs under the standing rule
auto_merge_decision = "Q#41"              # your decision that set that rule, cited in each merge's feed line
auto_merge_failures_to = "lead-x"         # told of a failed auto-merge, a failing review poll, a review stalled by bridge itself (not one only waiting on its owner) or a serve loop; default: the assistant
tell_repeated_errors = true               # the same handle is also told when one context logs the same error 3 times within 10 min in errors.log, once per burst (default false)
```

**Another team's code** (`[[restricted_paths]]`, none by default): a `gh pr create`, a body edit and a merge of a
PR changing a path listed here are refused until its body has a `<label>: why` section of 1-5 lines and `OK: #N`,
N a bridge message from the assistant saying OK. With `refusal` set the area is closed: a `gh pr create` (here or on
a worker host, from the files its gbridge reports) and a merge or auto-merge are refused with that text until the
body has a line `Area waiver: Q#N`, N your answered decision or blocked post; the answer itself is not read. A create
in a command that also runs a git command able to change the branch or its files (checkout, add, commit, pull; push
and read-only ones are fine) is refused, and on a worker host so is one whose files gbridge did not report (another
`--head`, a checkout outside its roots).

```toml
[[restricted_paths]]
path = "services/pricing/"
label = "Pricing service"
owner = "Sam"
refusal = "Sam's area: file an issue for Sam instead; a PR here needs your waiver"
```

**House texts** (`overlay_dir`): one `<slot>.md` per slot replaces or adds a passage of the roles and briefs. A
missing file keeps the generic text, or drops the line. `{owner}` and `{assistant}` are filled in where noted.

| Slot | Where it goes |
|---|---|
| `grooming.md` | the lead role and worker briefs, after the tracker rule ({owner}, {assistant}) |
| `lead-heavy-work.md` | the lead role's line on what it coordinates ({owner}, {assistant}) |
| `lead-reviews.md` | the lead role, before the merge rule ({owner}, {assistant}) |
| `assistant-rules.md` | Right Hand's role, in place of the generic deploy line ({owner}) |
| `brief-reviews.md` | worker briefs, in place of the generic Reviews and review doc rules ({owner}) |
| `doc-reviews.md` | bridge's request for a large PR's review doc |
| `issue-sync-grooming.md` | issue sync's note to a lead about issues held in grooming ({owner}) |
| `issue-sync-grooming-questions.md` | issue sync's note that the grooming bot waits for answers ({bot}) |
| `merge-rule.md` | how an approval names the merge rule (default "the merge rule") |
| `ready-to-merge.md` | how the "may merge" message says ready (default "ready to merge") |
| `host-worker-codex.md` | a host worker's brief, a note on running Codex there ({lead}); none by default |

House rules for the bridge skill go in `agent/skills/bridge/house.md` next to `SKILL.md`, which reads it when
present; it is ignored by git, so a link to a file of yours keeps it out of any commit.

A host worker reads them on its host: each start and reopen of one copies the top-level text files of
`~/.claude/skills/bridge` and of `overlay_dir` (when it is under your home) to the same paths under the host's home,
in the ssh call that starts it. Backups (`*.bak*`, `*.orig`, `*.proposed`) and hidden files stay behind; a file is
written only when its content differs, overlay files as 0600; a file only the host has is kept; one under a symlink
on the host is left alone, and named in the start's output when what it points at differs. Over 1 MB in all, nothing
is copied and the start says so. `review_doc_check.py` goes with them into the host's skill folder: the checks
`guild review doc` runs, as a script with no dependencies (`python3 review_doc_check.py <doc.html>`), for a host
without guild. `scripts/deploy.sh` runs `bridge sync-rules` after each deploy, which does the same copy to every
remote in `remotes` and checks each file there by sha256; a remote that cannot be reached or differs is a warning,
not a failed deploy.

**The people file** (`people_dir`): `people.toml` holds the keys about people, and once `people_dir` is set,
`config.toml` may not hold them, so a config you share or commit names no one:

```toml
owner_name = "Mira"                       # how agents name you
user_alias = "mira"                       # the name you post under on the board
review_author = "mira-gh"                 # your GitHub login: the review queue's PRs and your comments

[review_mention_people]                    # colleagues a review post may mention, by Slack member id
Sam = "U0123456789"
```

## Remote hosts

```toml
[[remotes]]
name = "devbox"
ssh = "devbox"            # a host from ~/.ssh/config
aliases = ["devbox-alt"]  # other names that reach the same machine
share_tabs = true         # host worker tabs share one connection; needs sshd MaxSessions above the tabs open there
```

Bridge lists the tmux sessions on each remote over ssh, shows the agents running there next to local ones, and knows
which local session drives which remote one. Without `[[remotes]]` nothing connects anywhere.

## Subscription limits

```toml
[[subscriptions]]
label = "Claude A"          # shown on the dashboard's header chip; never an email
kind = "claude"             # "claude", or "codex" (its limits come from codex_usage_homes)
account = "<account id>"    # claude only: .oauthAccount.accountUuid of ~/.claude.json on a machine signed in to it
plan = "Max"                # shown in the Spend page's table
```

Every dashboard page shows one small chip per subscription (`Claude A 68% · Wed 02:00`: the week used and its reset;
amber from 80%; `unknown` when no machine reported it in the last week). A Claude subscription's number comes from
`~/.guild/usage-by-tab.tsv`, which your Claude Code statusline script appends to: `time`, `session id`, `week %`,
`reset text` and the account id, tab-separated. The Spend page lists the machines and tabs seen on each account in the
last 24 hours and each machine's tokens per day over the last 7, read from Claude's `~/.claude/projects` transcripts
and Codex's session files; a machine in `[[remotes]]` or `[[usage_hosts]]` is read over the same ssh path, the transcripts counted every
10 minutes and the log every minute. Nothing but those files is read, and no credential.

```toml
[[usage_hosts]]                 # a machine read only for its token counts: no tabs, workers or tmux
name = "reviewbox"              # the machine's name in the Spend page's token table
ssh = "reviewbox"               # a host from ~/.ssh/config; python3 must be there
label = "reviewbox (PR reviews)"      # with status_file: its row in the Subscriptions table, week "unknown"
status_file = "~/.local/state/reviewbox-watch.json"   # a watcher status file on this machine
```

The row shows the status file's summary and time, and the header shows a "reviewbox limit reached" chip only while
that summary says the limits are "used up". Which account the host's tokens belong to is not read.

Bridge's short ssh calls to a host share one connection: its own master, under `~/.local/state/bridge/ssh`, whatever
your `~/.ssh/config` sets for multiplexing, closed 5 minutes after the last call. Each host worker tab keeps a
connection of its own, since sshd refuses sessions past `MaxSessions` (10 by default) on one connection, unless
`share_tabs` is set for that host: then tabs use the same connection, and when it drops every tab there reattaches.
