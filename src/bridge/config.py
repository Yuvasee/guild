import math
import os
import pwd
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HIDDEN_NAME_MARKS = ("🔒", "🔐", "🔏")
"""Tabs or workspaces whose name contains one of these are left out of the dashboard."""
AUTO_MERGE_MODES = ("off", "dry-run", "on")
AUTONOMY_CHOICES = MappingProxyType(
    {
        "merge": ("after-review", "alone", "hold"),
        "auto_merge": AUTO_MERGE_MODES,
        "prod_writes": ("ask", "never"),
        "new_issue": ("ask", "alone"),
        "verify": ("agent", "owner"),
    }
)
AUTONOMY_DEFAULTS = MappingProxyType(
    {"merge": "after-review", "prod_writes": "ask", "new_issue": "ask", "verify": "agent"}
)
AUTONOMY_REPO_KEYS = ("merge", "auto_merge")
NIGHT_ENDS_HOUR = 12
"""A night runs noon to noon: a night-word dream before midnight and the next small hours are the same night."""


@dataclass(frozen=True)
class Remote:
    name: str
    ssh: str
    aliases: tuple[str, ...] = ()
    """Other ssh host names that reach the same machine (e.g. a second ssh alias), for spotting who drives it."""
    share_tabs: bool = False
    """Host worker tabs attach through bridge's shared connection to the host: only for an sshd whose MaxSessions
    exceeds the tabs open there at once, since a session past it is refused and that tab cannot attach."""

    def host_names(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.ssh, self.name, *self.aliases)))


@dataclass(frozen=True)
class Subscription:
    label: str
    """Shown on the page in place of the account id, e.g. "Claude A"."""
    kind: str
    """"claude" or "codex"."""
    account: str = ""
    """A claude account's id, as the statusline logs it; empty for codex, whose limits come from codex_usage_homes."""
    plan: str = ""
    """The plan's name, shown in the Spend page's table."""


@dataclass(frozen=True)
class UsageHost:
    name: str
    """Shown as the machine in the Spend page's token table."""
    ssh: str
    label: str = ""
    """With status_file: the host's row in the Subscriptions table, e.g. "reviewbox (PR reviews)"."""
    status_file: str = ""
    """A watcher status file (~ allowed) on this machine: the row shows its summary and time, and the header a
    chip while the summary says the limits are used up."""


@dataclass(frozen=True)
class Watcher:
    path: str
    """A status JSON that a background job rewrites after every run; ~ is expanded when read."""
    name: str = ""
    """Shown while the file is missing or unreadable; otherwise the file names itself."""
    alert_to: str = ""
    """Who hears this watcher leave ok and come back, in place of watcher_alert_to."""


@dataclass(frozen=True)
class PageLink:
    name: str
    url: str
    """http or https only; the page opens it in a new tab."""


@dataclass(frozen=True)
class RestrictedPath:
    path: str
    """A repo-relative file or directory another team owns, e.g. services/pricing/."""
    label: str
    owner: str
    refusal: str = ""
    """When set, the area is closed and this text is its refusal: a PR into it opens only as a draft and merges only
    with an approval waiver; no why or OK opens it."""

    def covers(self, file: str) -> bool:
        prefix = self.path.strip("/")
        return file == prefix or file.startswith(prefix + "/")


@dataclass(frozen=True)
class Config:
    def has_sandbox(self, repo: str) -> bool:
        return repo.casefold() in {r.casefold() for r in self.sandbox_repos}

    issue_prefixes: tuple[str, ...] = ()
    agtermctl: str = "agtermctl"
    user_alias: str = ""
    issue_url: str = ""
    linear_api_key_file: str = ""
    remotes: tuple[Remote, ...] = ()
    """Template for issue links, e.g. https://linear.app/acme/issue/{key}."""
    pr_repo_aliases: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    pr_short_names: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    """Short names sessions write for a repo, as in web#12: the page links them to that owner/repo's PR."""
    project_short_names: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    """The PR table's name for a Linear project, by its full name; others are cut to fit the column."""
    assistant_handle: str = "aide"
    """The one session that may relay the user's answers to posts (`guild answer`)."""
    lead_skills: tuple[str, ...] = ("bridge", "agterm", "pod")
    """The only skills a lead or the assistant may load; a skill's body would stay in their context for good."""
    owner_name: str = "the owner"
    """How sessions and messages to leads name the person who leads the guild; the page itself says "you"."""
    night_words: tuple[str, ...] = ("Good night",)
    """What the owner says at the end of the day: the night's dreams follow."""
    morning_words: tuple[str, ...] = ("Good morning",)
    """What the owner says in the morning to run the morning report (`guild day`)."""
    confusion_phrases: tuple[str, ...] = (
        "не понимаю",
        "непонятно",
        "не понял",
        "что это значит",
        "don't understand",
        "unclear",
        "what does … mean",
        "confusing",
    )
    """What `guild stats week` counts as the owner not understanding; … stands for a few words."""
    compact_at_tokens: int = 0
    """Context size at which a session saves notes and, in agterm, bridge compacts it right after; 0 is off."""
    parallel_streams: tuple[str, ...] = ()
    """Lead domains the owner made standing streams outside the cycle's priority projects, each with its own backlog."""
    mention_comment_author: bool = True
    """Whether a reply to a colleague's PR comment starts with @their login; off, it does not ping them again."""
    review_org: str = ""
    """GitHub org of the review queue; empty turns the queue and all its jobs off."""
    review_author: str = ""
    """The GitHub account the queue's PRs and the user's comments come from."""
    review_bot_logins: tuple[str, ...] = ()
    """Accounts whose reviews and review requests do not mean a person has seen the PR."""
    review_ui_paths: tuple[str, ...] = ()
    """Globs of UI code: a PR that changes a file there, other than a test, gets a review doc with a screenshot."""
    review_design_section: bool = False
    """Whether the review doc of a PR that changes a .tsx or .jsx file under review_ui_paths must have a Design section:
    each state beside the design's, with the differences, or why there is no design."""
    review_doc_video_since: int | None = None
    """Epoch ms, written in config as an ISO time with its zone. A PR whose review doc was first registered at or after
    it is not ready for the owner until the doc has a video or a reason for none. None: no video is asked for."""
    backport_bases: tuple[str, ...] = ()
    backports_after_main: bool = False
    """A PR onto a backport branch is opened and merged only once every PR it copies is merged into the default
    branch and the owner ordered that copy (a 'Backport order: Q#N' line); a PR that reverts one merged into that
    branch passes."""
    review_ignored_posts: tuple[str, ...] = ()
    """Slack ts of review-channel posts that publish nothing (say, a digest that listed PRs)."""
    agent_prefix_from_ms: int = 0
    """When agents began starting their GitHub posts with the agent prefix (epoch ms). A comment under the shared
    account from before it, with neither the prefix nor a mark, stays unclear; 0: the prefix always decides."""
    host_worker_disabled_plugins: tuple[str, ...] = ()
    """Claude plugins turned off for host workers besides the defaults, e.g. one that must have a single poller."""
    worker_denied_mcp_servers: tuple[str, ...] = ()
    """MCP server names (e.g. "claude.ai Gmail") no Claude worker, local or on a host, may use; a Codex worker has
    only the servers its own Codex home names."""
    worker_denied_tools: tuple[str, ...] = ()
    """Claude Code tool names (e.g. "Artifact") no Claude worker may use, local or on a host, wherever it starts."""
    review_excluded_repos: tuple[str, ...] = ()
    """owner/repo whose PRs never enter the review queue: no owner queue, no approval gate, no Slack post."""
    sandbox_repos: tuple[str, ...] = ()
    """owner/repo whose PRs get a sandbox: the PRs table links each one's sandbox card while the sandbox answers."""
    sandbox_app_url: str = ""
    """A sandbox's app address with {number} for the PR number; empty means no sandbox is probed and no link shows."""
    pr_issue_exempt_repos: tuple[str, ...] = ()
    """owner/repo of review_org whose PRs may name no issue: the guard lets gh pr create pass, the queue marks none."""
    """Base-branch globs (e.g. "release/*") whose PRs need no approval when their diff equals merged default-branch PRs
    they name; empty turns that off."""
    laptop_agent_cap: int = 0
    """Agents working at once on this Mac, leads and workers alike; 0 = no cap. Over it, guild worker queues."""
    worker_model: str = ""
    """The model a reopened host worker starts on when its record names none; `guild worker --model` names it now."""
    worker_host: str = ""
    """A [[remotes]] name where `guild worker` runs Claude by default, in tmux; empty runs workers on this Mac."""
    worker_path_map: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    """Local checkout (~ allowed) to the same checkout's absolute path on worker_host."""
    worker_host_watcher: str = ""
    """The [[watchers]] name that watches worker_host's Claude; while it reads failed, workers start on this Mac."""
    worker_codex_homes: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    """Lead handle to a Codex home (~ allowed) with its own login and bridge's hooks: while that lead itself runs
    Codex, its `guild worker` starts Codex there, on this Mac, instead of Claude."""
    codex_usage_homes: tuple[str, ...] = ()
    """Codex homes (~ allowed) on one account: `guild day` reports that account's usage from their newest rollout."""
    worker_trust_roots: tuple[str, ...] = ()
    """The owner's folders (~ allowed): a Mac worker's folder under one that Claude Code has not trusted yet is marked
    trusted at launch; elsewhere guild worker refuses it, since Claude would wait at its trust dialog."""
    heavy_job_load_per_core: float = 3.0
    """Load average per core over which a heavy check started on this Mac (a full test run, a build) gets a note to
    run it on worker_host; 0 turns the note off."""
    gh_quota_reserve: int = 1500
    """Core GitHub quota a worker's gh call must leave: below it the call is refused until the reset; 0 turns the
    guard off. Leads, the assistant and bridge's own polling keep this reserve for themselves."""
    members_only: bool = False
    """Only the assistant, the leads and the tabs under either are in Guild: any other session gets no context from
    bridge's hooks, no one can message it, and its bridge post, board, send, focus and claim are refused. Off, every
    unlocked session takes part."""
    actionlint_on_push: bool = False
    """Whether the guard runs actionlint on the workflow files a git push changes and refuses the push when it
    fails; a machine without actionlint passes."""
    host_script_check: bool = False
    """Whether a worker host reads each shell script a command runs and sends the guard each one that names a push,
    merge, close or 🤖 (the agent prefix), to refuse one that does it: the guard reads only the command's own text."""
    assistant_result_block: bool = False
    """The assistant's turn that ends with a link or a PR/issue key and posted nothing to the feed is blocked once, to
    post a result or to `bridge post skip` it. Its turn that ends with more than three lines, whatever started the
    turn, is blocked until it posts, and a skip does not end it.
    Off, it gets a hint at its next prompt."""
    answers_to_you: bool = False
    """The dashboard's Answers shows the assistant's answers to the owner (on an ask of theirs, or in a thread they
    started) on top and folds every other post below, and the assistant's done or insight post needs --ask, --corrects
    or --fyi. Off, Answers is one list and the assistant posts as anyone does."""
    file_history_on_first_touch: bool = False
    """The first Read, Edit, Write or MultiEdit of a file in a session adds the file's last 8 commits to the model's
    context (at most about 400 tokens, once per file per session). Off, a file's history is never added."""
    ask_claim_not_built: bool = False
    """`guild ask done --claim` on an ask that has refs needs a line starting "Not built:" naming what the refs
    asked for and was not built, or "Not built: none". Off, a claim needs no such line."""
    stats_from_daily_stats: bool = False
    """serve records each /stats line's value per day in the database every 30 minutes, and the page reads only that
    record. Off, serve records nothing and the page counts from transcripts, GitHub and the database at each load."""
    tell_repeated_errors: bool = False
    """One context logging the same error 3 times within 10 minutes is told to auto_merge_failures_to, else the
    assistant. It is told again only after 10 minutes without it. Off, no one reads errors.log."""
    review_post_dry_run: bool = True
    """Writes the Slack post to a log instead of sending it."""
    review_channel_id: str = ""
    review_owner_slack_id: str = ""
    """The owner's Slack user id: their review post that asks a mentioned colleague a question holds the merge. Empty:
    no post is known as theirs, so none holds."""
    publish_answer_words: tuple[str, ...] = ("Publish",)
    """First words of a card's answer that make it the owner's Publish, for `guild review published --decision`."""
    review_mention_people: tuple[tuple[str, str], ...] = ()
    """(name, Slack user id) of colleagues the owner may mention in a review post, in the order the form shows them."""
    review_checkouts_dir: str = ""
    """Where each repo's main checkout lives, by repo name."""
    review_worktrees_dir: str = ""
    """Where large PRs' review worktrees go; empty prepares none."""
    review_setup_scripts: tuple[tuple[str, str], ...] = ()
    """(owner/repo, script path in the repo) for repos that build their own dev env; run in each review worktree in
    place of bridge's generic one."""
    dream_leads: tuple[str, ...] = ()
    """Leads whose night `guild dream` runs when it names none, and bridge serve runs every night; "all" is every lead
    and the assistant."""
    dream_hour: int = 3
    """From this hour until noon in the work timezone, bridge serve dreams dream_leads that have not dreamed since the
    noon before: the night word's dream counts, and a Mac asleep the whole time skips the night."""
    dream_model: str = "opus"
    dream_timeout_s: int = 150
    """One dream's wall limit: the Mac may go to sleep soon after the night word."""
    watchers: tuple[Watcher, ...] = ()
    watcher_alert_to: str = ""
    """Who hears, once, that a watcher left ok and when it is back; empty sends nothing. A lead or the assistant is
    told at once; another session only at its next turn, as with any peer message."""
    watcher_escalate_after_min: int = 60
    """A watcher still not ok this long after it left ok is named to the assistant, once."""
    links: tuple[PageLink, ...] = ()
    restricted_paths: tuple[RestrictedPath, ...] = ()
    """Another team's code: a PR changing it needs a short why and the assistant's OK in its body."""
    prod_kube_contexts: tuple[str, ...] = ()
    """Kube contexts that are production, as names or fnmatch patterns (acme-prod, *-prod): the guard lets kubectl and
    helm only read there."""
    rerun_failed_refusals: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    """owner/repo to the message that refuses gh run rerun --failed or --job there: its CI needs the whole run again."""
    prod_aws_profiles: tuple[str, ...] = ()
    """AWS profiles that are production (--profile, AWS_PROFILE), as names or fnmatch patterns, for the rule list."""
    secret_dirs: tuple[str, ...] = ()
    """Directories of secret files (~ allowed): the shell guard refuses printing a file inside one."""
    prod_kube_writable_namespaces: tuple[str, ...] = ()
    """Namespaces on a production context where kubectl and helm may write too, as names or fnmatch patterns
    (staging, pr-*): only when the command names its namespace literally with -n and no cluster-wide kind."""
    work_timezone: str = ""
    """IANA zone of the team's working hours (09-19) for daytime-only nudges; empty is this machine's zone."""
    work_days: tuple[int, ...] = (0, 1, 2, 3, 4)
    """Working days as datetime.weekday() counts them: Monday is 0."""
    weekly_task_day: int | None = None
    """The weekday (Monday is 0) the weekly task is sent on, from 09:00, by bridge serve or `guild day`, or the next
    day when that one sent none; None sends nothing."""
    weekly_task_to: str = ""
    """The lead or the assistant the weekly task goes to, as an ask of theirs."""
    weekly_task_file: str = ""
    """The task's text; '{week}' in it becomes the week, e.g. 2026-w47."""
    review_bot_name: str = "ReviewBot"
    """The review bot as people name it: its approval counts, and a review doc's Reviews section may name it."""
    no_issue_repos: tuple[str, ...] = ()
    """Repos whose PRs carry no issue id: the lead role and the worker rules say so."""
    required_reviews: tuple[str, ...] = ()
    """Reviews a large PR's doc must name in its Reviews section before it is ready for the owner."""
    review_bot_ssh: str = ""
    """ssh host where gh is logged in as the review bot; its credentials stay there. Empty turns force-approve off."""
    review_stall_status: str = ""
    """Commit status context the review bot sets red on a PR it stalled on; empty watches none."""
    review_channel_name: str = "the review channel"
    """How texts name the chat channel of review posts (review_channel_id)."""
    review_owner_label: str = ""
    """GitHub label bridge puts on a queue PR once the owner pressed Publish, and refuses to agents; empty is off."""
    review_gate_reminders: bool = False
    """A gate holding a ready PR out of the owner's review order is told to its owner again after 4 h, then daily."""
    review_gate_list: bool = False
    """The assistant gets one list a day of every gate holding a ready PR for over 24 h, and of every PR waiting over
    24 h on a colleague to re-review a changes request we answered."""
    review_digest_rereview: bool = False
    """The review channel's digest also lists PRs a colleague approved while another's changes-requested review still
    stands though we answered it, naming who must re-review."""
    stack_parent_merged_notice: bool = False
    """When a PR others are stacked on merges, the owner of those is told once to merge its base branch into them."""
    review_stale_drafts: bool = False
    """A GitHub draft with no push, comment or edit for 7 days is told once to its lead: finish or close."""
    issue_stale_list: bool = False
    """The issue sweep also reads the issues In Progress, and the assistant's daily list names ours with no open or
    merged PR naming them and no change in Linear for 7 days. The daily list goes out from the review poll, which runs
    only with review_org and review_author set."""
    ask_stale_list: bool = False
    """The assistant's daily list also names every live ask with no note or state change for 3 days; it goes out from
    the review poll, which runs only with review_org and review_author set."""
    ask_spot_check: bool = True
    """The assistant gets a daily random sample of the asks leads verified, to check again; false turns it off."""
    linear_require_project: bool = False
    """A new Linear issue without a project is refused (the save_issue hook and guild linear create), and so is a gh pr
    create whose named issues are all in none; off by default."""
    linear_require_status_and_basis: bool = False
    wake_fellow_workers: bool = False
    """A worker's mail to another worker of the same lead wakes its idle tab, in the usual batches."""
    """A new Linear issue without a status other than Triage and a Basis: Q#N line is refused (the Linear create hooks
    and guild linear create), and leads and workers are told so; off by default."""
    pr_issue_in_title_or_branch: bool = False
    """A PR's issue key counts only in its title or branch, where the review page reads it, not in its body; backports
    are exempt. Off by default: the body counts too."""
    """A new Linear issue without a project is refused (the save_issue hook and guild linear create); off by default."""
    issue_no_project_recheck_minutes: int = 0
    """How soon the review poll asks Linear again for an open PR's issue it last saw without a project; 0 waits the
    six hours it waits for any cached project."""
    grooming_states: tuple[str, ...] = ()
    """Tracker states issue sync never moves an issue out of, lowercase; their leads are told once instead."""
    ready_states: tuple[str, ...] = ()
    """Tracker states the grooming bot leaves an issue in once grooming is done, lowercase: issue sync moves such an
    issue of a lead's project to In Progress with no work on it yet, when its last state change is grooming_bot's
    move out of a grooming state into one of these, made in the last ready_handoff_days. A state also in
    grooming_states stays put."""
    ready_handoff_days: int = 2
    """How recent the grooming bot's hand-off must be. A sweep sees one within minutes while the service runs; two days
    cover a Mac closed overnight or for a day, and an older one is backlog its lead has already had time to see."""
    grooming_bot: str = ""
    """The tracker user whose comments ask an issue's grooming questions; empty leaves its comments unread."""
    grooming_questions_re: str = ""
    """Matches the start of the grooming bot's comment that asks questions; its group 1 captures how many.
    Empty leaves its comments unread."""
    dashboard_port: int = 8765
    """The dashboard's port on this Mac, also in the page links agents are given."""
    guild_workspace: str = "\U0001f441 GUILD"
    """The agterm workspace that holds the leads' tabs and the assistant's."""
    pages_dir: str = "~/pages"
    """Where published pages' sources live, one folder per slug."""
    disk_folders: tuple[str, ...] = ()
    """Worktree folders the disk check measures (~ allowed)."""
    subscriptions: tuple[Subscription, ...] = ()
    """The accounts whose weekly limits the page's header shows, one [[subscriptions]] table each."""
    usage_hosts: tuple[UsageHost, ...] = ()
    """Machines read over ssh only for their token counts, one [[usage_hosts]] table each; nothing else runs there."""
    spend_file: str = ""
    """JSON file another process writes with the week's token spend (~ allowed); the page's Spend this week block
    reads it, and is hidden while this is empty or the file is missing."""
    review_generated_files: tuple[str, ...] = ()
    """File names (fnmatch on the base name) left out of a PR's line count, besides lockfiles."""
    review_python_paths: tuple[str, ...] = ()
    """Repo-relative Python source roots that review worktrees add to the editor's and each service's import paths."""
    overlay_dir: str = ""
    host_sync_dirs: tuple[str, ...] = ()
    """More folders under home that every deploy copies to each worker host with their subfolders (skills a host
    worker also uses); the bridge skill and overlay_dir go anyway."""
    """Folder of this install's own texts (house rules), one <slot>.md per named slot; empty uses the generic texts."""
    people_dir: str = ""
    """Local folder whose people.toml holds the keys about people (PEOPLE_KEYS); set, config.toml may not hold them."""
    lead_tool_calls_without_worker: int = 60
    """A lead's tab that makes this many tool calls since `guild worker` last accepted a start or reopen from it is
    told once, and so is the assistant; 0 is off."""
    batch_count: int = 10
    """An idle tab is woken or typed into once this many messages bridge would type wait for it, the oldest waited
    batch_age_min, or one goes now; a busy tab's hooks deliver as they come."""
    batch_age_min: float = 5.0
    """The longest such a message waits for its batch; 0 wakes for each message at once."""
    batch_on_age_min: float = 0.0
    """The last batch_age_min that was on, kept by `guild batch off` for `guild batch on`; 0 means none."""
    shadow_filter: bool = False
    """Judges each message to a team lead after delivery, as a wake-up filter would, and only logs the verdict."""
    shadow_filter_url: str = "https://api.typesafe.ai/v1/systemone"
    shadow_filter_threshold: float = 0.2
    """A message the model gives at least this chance of needing the lead now would go at once."""
    shadow_filter_key_file: str = ""
    """File holding the classifier's API key (~ allowed); read for each call, never copied; doc_screen uses it too."""
    shadow_filter_refusal_phrases: tuple[str, ...] = ("Live now:", "is refused unless", "now refuses")
    """A message to a lead containing one of these (any case) announces a new refusal or rule and goes at once."""
    ask_autoclose_decision: str = ""
    """The owner's decision that verified asks close (e.g. "Q#12"), cited in each close on verification."""
    verifier_lead: str = ""
    """The verification lead: it verifies every claim while its tab is live and it is neither the ask's owner, its
    claimer nor the claimer's lead (otherwise, or when empty, another live lead with the fewest open verifications), and
    gets each night's new dreams to find candidate rules in (empty: nobody)."""
    doc_format_trial_prs: tuple[str, ...] = ()
    """PRs (owner/repo#N) whose review doc is a trial of a new format with the owner: guild review doc skips the
    format rules for them and keeps the rest (stale head, changed lines, other PR numbers)."""
    doc_screen: bool = False
    """Sends each visible sentence of a registered review doc to the classifier (shadow_filter_url) and prints the
    sentences it flags as warnings. Needs shadow_filter_key_file."""
    auto_merge: str = "off"
    """off, dry-run (logs what it would merge) or on: bridge merges a queue PR by itself under the owner's standing
    rule (the owner published it or pressed Merge, a colleague approved, CI green, the review bot cleared the head, no
    PR it merges after open)."""
    autonomy: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    """The keys set in [autonomy] except auto_merge, which the table sets in auto_merge above."""
    autonomy_repos: Mapping[str, Mapping[str, str]] = field(default_factory=lambda: MappingProxyType({}))
    """Per "org/repo", casefolded as GitHub matches it: the merge and auto_merge set in [autonomy.repo."org/repo"]."""
    auto_merge_decision: str = ""
    """The owner's decision that set the standing rule (e.g. "Q#12"), cited in each merge's feed line."""
    auto_merge_failures_to: str = ""
    """Handle told of bridge's own failures: an automatic merge that fails, in place of the assistant; a failing review
    poll and a review state stalled past its limit, beside it. Empty: the assistant alone."""

    def autonomy_for(self, key: str, repo: str | None = None) -> str:
        """The autonomy setting for key: the repo's own, else [autonomy], else the default."""
        if key not in AUTONOMY_CHOICES:
            raise KeyError(key)
        if repo is not None and key in self.autonomy_repos.get(repo.casefold(), {}):
            return self.autonomy_repos[repo.casefold()][key]
        if key == "auto_merge":
            return self.auto_merge
        return self.autonomy.get(key, AUTONOMY_DEFAULTS[key])

    def is_auto_merge_possible(self) -> bool:
        """False only when auto_merge is off globally and in every repo that sets it."""
        return self.autonomy_for("auto_merge") != "off" or any(
            r.get("auto_merge", "off") != "off" for r in self.autonomy_repos.values()
        )

    @property
    def owner_name_at_start(self) -> str:
        return self.owner_name[:1].upper() + self.owner_name[1:]

    @property
    def owner_names(self) -> list[str]:
        """The names a text may call the owner by: their name, board alias and GitHub login."""
        return [n for n in dict.fromkeys((self.owner_name, self.user_alias, self.review_author)) if n]

    @property
    def review_names(self) -> tuple[str, ...]:
        """The reviews a Reviews section is read for: the required ones, then the bot."""
        return tuple(dict.fromkeys(n for n in (*self.required_reviews, self.review_bot_name) if n))

    def hides(self, *names: str | None) -> bool:
        return any(n and any(mark in n for mark in HIDDEN_NAME_MARKS) for n in names)

    def pr_repo_for(self, repo: str | None) -> str | None:
        """Where a "PR #12" points when a session's cwd is a repo that has no PRs of its own."""
        return self.pr_repo_aliases.get(repo, repo) if repo else None


def guild_home() -> Path | None:
    """The folder that holds all of this Guild; None for the Guild at the default paths."""
    folder = os.environ.get("GUILD_HOME")
    # Hooks and the launchd service keep it and run in other folders.
    return Path(folder).absolute() if folder else None


def map_guild_home_to_name(home: Path) -> str:
    return home.name.removeprefix(".guild-")


def claude_command() -> str:
    """What starts this Guild's Claude: a new agterm tab has the app's environment, so only its launcher sets it."""
    home = guild_home()
    return str(home / "bin" / f"claude-{map_guild_home_to_name(home)}") if home else "claude"


def state_dir() -> Path:
    home = guild_home()
    return Path(os.environ.get("BRIDGE_STATE_DIR") or (home / "state" if home else Path.home() / ".local/state/bridge"))


def convert_shell_to_guild_folders(shell_text: str) -> str:
    """Shell written for the default state and Claude folders, reading this Guild's own instead."""
    home = guild_home()
    if home is None:
        return shell_text
    own = re.sub(r'([\\"$`}])', r"\\\1", str(home))
    return shell_text.replace("$HOME/.local/state/bridge", f"{own}/state").replace("$HOME/.claude", f"{own}/claude")


def db_path() -> Path:
    return state_dir() / "bridge.db"


def config_path() -> Path:
    default = (guild_home() or Path.home() / ".config/bridge") / "config.toml"
    return Path(os.environ.get("BRIDGE_CONFIG") or default)


def usage_log_path() -> Path:
    return (guild_home() or Path.home() / ".guild") / "usage-by-tab.tsv"


def claude_config_dir() -> Path:
    home = guild_home()
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (home / "claude" if home else Path.home() / ".claude"))


def slack_token_path() -> Path:
    home = guild_home()
    return home / "secrets/slack" if home else Path.home() / ".secrets/slack"


def map_path_to_shown(path: Path) -> str:
    """With ~ for the home folder, as texts for people and agents name a path."""
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def claude_sessions_dir() -> Path:
    return Path(os.environ.get("BRIDGE_CLAUDE_SESSIONS_DIR") or claude_config_dir() / "sessions")


def is_scratch_state_on_live_sessions() -> bool:
    """A bridge with its own state reading the account's own Claude sessions knows their tabs but none of its leads."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    live_sessions = claude_sessions_dir().resolve() == home / ".claude/sessions"
    return live_sessions and state_dir().resolve() != home / ".local/state/bridge"


def claude_projects_dir() -> Path:
    return Path(os.environ.get("BRIDGE_CLAUDE_PROJECTS_DIR") or claude_config_dir() / "projects")


PEOPLE_KEYS = ("owner_name", "user_alias", "review_author", "review_owner_slack_id", "review_mention_people")
PEOPLE_FILE = "people.toml"


def load_config() -> Config:
    path = config_path()
    if not path.exists():
        return Config()
    with path.open("rb") as f:
        raw = tomllib.load(f)
    return map_toml_to_config(merge_people_file(raw))


@cache
def _read_dashboard_url(path: Path) -> str:
    return f"http://127.0.0.1:{load_config().dashboard_port}"


def dashboard_url() -> str:
    """Read once per process: page links are matched in every message, far from any Config."""
    return _read_dashboard_url(config_path())


def merge_people_file(raw: dict[str, object]) -> dict[str, object]:
    """People data lives outside config.toml when people_dir is set, so a shared config never carries it."""
    people_dir = raw.get("people_dir", "")
    if not people_dir:
        return raw
    if not isinstance(people_dir, str):
        raise ValueError("people_dir must be a string")
    misplaced = [key for key in PEOPLE_KEYS if key in raw]
    if misplaced:
        raise ValueError(f"{', '.join(misplaced)} belong in {PEOPLE_FILE} under people_dir, not in config.toml")
    path = Path(people_dir).expanduser() / PEOPLE_FILE
    if not path.exists():
        return raw
    with path.open("rb") as f:
        people = tomllib.load(f)
    unknown = sorted(set(people) - set(PEOPLE_KEYS))
    if unknown:
        raise ValueError(f"{path} may hold only {', '.join(PEOPLE_KEYS)}; not {', '.join(unknown)}")
    return {**raw, **people}


def read_overlay(config: Config, slot: str, default: str = "", **fields: str) -> str:
    """This install's text for a named slot: <overlay_dir>/<slot>.md without its final newline, else the default.
    Fields such as {owner} are filled in; a text whose braces do not parse is used as written."""
    path = Path(config.overlay_dir).expanduser() / f"{slot}.md" if config.overlay_dir else None
    text = path.read_text(encoding="utf-8").removesuffix("\n") if path is not None and path.is_file() else default
    try:
        return text.format_map(fields)
    except (KeyError, IndexError, ValueError):
        return text


def map_toml_to_config(raw: dict[str, object]) -> Config:
    defaults = Config()
    raw_prefixes = raw.get("issue_prefixes", [])
    prefixes = cast(list[object], raw_prefixes) if isinstance(raw_prefixes, list) else None
    if prefixes is None or not all(isinstance(p, str) for p in prefixes):
        raise ValueError("issue_prefixes must be a list of strings")
    config = Config(
        issue_prefixes=tuple(str(p) for p in prefixes),
        agtermctl=_str(raw, "agtermctl", defaults.agtermctl),
        user_alias=_str(raw, "user_alias", defaults.user_alias),
        issue_url=_str(raw, "issue_url", defaults.issue_url),
        linear_api_key_file=_str(raw, "linear_api_key_file", defaults.linear_api_key_file),
        remotes=tuple(map_table_to_remote(t) for t in _tables(raw, "remotes")),
        pr_repo_aliases=MappingProxyType(_str_table(raw, "pr_repo_aliases")),
        pr_short_names=MappingProxyType(_str_table(raw, "pr_short_names")),
        project_short_names=MappingProxyType(_str_table(raw, "project_short_names")),
        assistant_handle=_str(raw, "assistant_handle", defaults.assistant_handle),
        lead_skills=_str_list(raw, "lead_skills", defaults.lead_skills),
        owner_name=_str(raw, "owner_name", defaults.owner_name),
        night_words=_str_list(raw, "night_words", defaults.night_words),
        morning_words=_str_list(raw, "morning_words", defaults.morning_words),
        confusion_phrases=_str_list(raw, "confusion_phrases", defaults.confusion_phrases),
        compact_at_tokens=_int(raw, "compact_at_tokens", defaults.compact_at_tokens),
        parallel_streams=_str_list(raw, "parallel_streams", defaults.parallel_streams),
        mention_comment_author=_bool(raw, "mention_comment_author", defaults.mention_comment_author),
        review_org=_str(raw, "review_org", defaults.review_org),
        review_author=_str(raw, "review_author", defaults.review_author),
        review_bot_logins=_str_list(raw, "review_bot_logins", defaults.review_bot_logins),
        review_ui_paths=_str_list(raw, "review_ui_paths", defaults.review_ui_paths),
        review_design_section=_bool(raw, "review_design_section", defaults.review_design_section),
        review_doc_video_since=_time_or_none(raw, "review_doc_video_since"),
        backport_bases=_str_list(raw, "backport_bases", defaults.backport_bases),
        backports_after_main=_bool(raw, "backports_after_main", defaults.backports_after_main),
        review_excluded_repos=_str_list(raw, "review_excluded_repos", defaults.review_excluded_repos),
        sandbox_repos=_str_list(raw, "sandbox_repos", defaults.sandbox_repos),
        sandbox_app_url=_str(raw, "sandbox_app_url", defaults.sandbox_app_url),
        pr_issue_exempt_repos=_str_list(raw, "pr_issue_exempt_repos", defaults.pr_issue_exempt_repos),
        laptop_agent_cap=_int(raw, "laptop_agent_cap", defaults.laptop_agent_cap),
        worker_model=_str(raw, "worker_model", defaults.worker_model),
        worker_host=_str(raw, "worker_host", defaults.worker_host),
        worker_path_map=MappingProxyType(map_table_to_worker_path_map(_str_table(raw, "worker_path_map"))),
        worker_host_watcher=_str(raw, "worker_host_watcher", defaults.worker_host_watcher),
        worker_trust_roots=_str_list(raw, "worker_trust_roots", defaults.worker_trust_roots),
        worker_codex_homes=MappingProxyType(_str_table(raw, "worker_codex_homes")),
        codex_usage_homes=_str_list(raw, "codex_usage_homes", defaults.codex_usage_homes),
        heavy_job_load_per_core=_non_negative(raw, "heavy_job_load_per_core", defaults.heavy_job_load_per_core),
        gh_quota_reserve=int(_non_negative(raw, "gh_quota_reserve", defaults.gh_quota_reserve)),
        members_only=_bool(raw, "members_only", defaults.members_only),
        actionlint_on_push=_bool(raw, "actionlint_on_push", defaults.actionlint_on_push),
        host_script_check=_bool(raw, "host_script_check", defaults.host_script_check),
        assistant_result_block=_bool(raw, "assistant_result_block", defaults.assistant_result_block),
        answers_to_you=_bool(raw, "answers_to_you", defaults.answers_to_you),
        file_history_on_first_touch=_bool(raw, "file_history_on_first_touch", defaults.file_history_on_first_touch),
        ask_claim_not_built=_bool(raw, "ask_claim_not_built", defaults.ask_claim_not_built),
        stats_from_daily_stats=_bool(raw, "stats_from_daily_stats", defaults.stats_from_daily_stats),
        tell_repeated_errors=_bool(raw, "tell_repeated_errors", defaults.tell_repeated_errors),
        review_post_dry_run=_bool(raw, "review_post_dry_run", defaults.review_post_dry_run),
        review_ignored_posts=_str_list(raw, "review_ignored_posts", defaults.review_ignored_posts),
        agent_prefix_from_ms=_int(raw, "agent_prefix_from_ms", defaults.agent_prefix_from_ms),
        host_worker_disabled_plugins=_str_list(
            raw, "host_worker_disabled_plugins", defaults.host_worker_disabled_plugins
        ),
        worker_denied_mcp_servers=_str_list(raw, "worker_denied_mcp_servers", defaults.worker_denied_mcp_servers),
        worker_denied_tools=_str_list(raw, "worker_denied_tools", defaults.worker_denied_tools),
        review_channel_id=_str(raw, "review_channel_id", defaults.review_channel_id),
        review_owner_slack_id=_str(raw, "review_owner_slack_id", defaults.review_owner_slack_id),
        review_mention_people=map_table_to_mention_people(_str_table(raw, "review_mention_people")),
        review_checkouts_dir=_str(raw, "review_checkouts_dir", defaults.review_checkouts_dir),
        review_worktrees_dir=_str(raw, "review_worktrees_dir", defaults.review_worktrees_dir),
        review_setup_scripts=map_table_to_setup_scripts(_str_table(raw, "review_setup_scripts")),
        dream_leads=_str_list(raw, "dream_leads", defaults.dream_leads),
        dream_hour=_dream_hour(raw),
        dream_model=_str(raw, "dream_model", defaults.dream_model),
        dream_timeout_s=_int(raw, "dream_timeout_s", defaults.dream_timeout_s),
        watchers=tuple(map_table_to_watcher(t) for t in _tables(raw, "watchers")),
        watcher_alert_to=_str(raw, "watcher_alert_to", defaults.watcher_alert_to).strip(),
        watcher_escalate_after_min=_positive(raw, "watcher_escalate_after_min", defaults.watcher_escalate_after_min),
        links=tuple(map_table_to_link(t) for t in _tables(raw, "links")),
        restricted_paths=tuple(map_table_to_restricted_path(t) for t in _tables(raw, "restricted_paths")),
        prod_kube_contexts=_str_list(raw, "prod_kube_contexts", defaults.prod_kube_contexts),
        rerun_failed_refusals=MappingProxyType(_str_table(raw, "rerun_failed_refusals")),
        prod_aws_profiles=_str_list(raw, "prod_aws_profiles", defaults.prod_aws_profiles),
        secret_dirs=_str_list(raw, "secret_dirs", defaults.secret_dirs),
        prod_kube_writable_namespaces=_str_list(
            raw, "prod_kube_writable_namespaces", defaults.prod_kube_writable_namespaces
        ),
        work_timezone=_zone(raw, "work_timezone", defaults.work_timezone),
        work_days=_weekdays(raw, "work_days", defaults.work_days),
        weekly_task_day=_weekday_or_none(raw, "weekly_task_day"),
        weekly_task_to=_str(raw, "weekly_task_to", defaults.weekly_task_to),
        weekly_task_file=_str(raw, "weekly_task_file", defaults.weekly_task_file),
        review_bot_name=_str(raw, "review_bot_name", defaults.review_bot_name),
        review_bot_ssh=_str(raw, "review_bot_ssh", defaults.review_bot_ssh).strip(),
        no_issue_repos=_str_list(raw, "no_issue_repos", defaults.no_issue_repos),
        publish_answer_words=_str_list(raw, "publish_answer_words", defaults.publish_answer_words),
        required_reviews=_str_list(raw, "required_reviews", defaults.required_reviews),
        review_stall_status=_str(raw, "review_stall_status", defaults.review_stall_status),
        review_channel_name=_str(raw, "review_channel_name", defaults.review_channel_name),
        review_owner_label=_str(raw, "review_owner_label", defaults.review_owner_label).strip(),
        review_gate_reminders=_bool(raw, "review_gate_reminders", defaults.review_gate_reminders),
        review_gate_list=_bool(raw, "review_gate_list", defaults.review_gate_list),
        review_digest_rereview=_bool(raw, "review_digest_rereview", defaults.review_digest_rereview),
        stack_parent_merged_notice=_bool(raw, "stack_parent_merged_notice", defaults.stack_parent_merged_notice),
        review_stale_drafts=_bool(raw, "review_stale_drafts", defaults.review_stale_drafts),
        issue_stale_list=_bool(raw, "issue_stale_list", defaults.issue_stale_list),
        ask_stale_list=_bool(raw, "ask_stale_list", defaults.ask_stale_list),
        ask_spot_check=_bool(raw, "ask_spot_check", defaults.ask_spot_check),
        linear_require_project=_bool(raw, "linear_require_project", defaults.linear_require_project),
        wake_fellow_workers=_bool(raw, "wake_fellow_workers", defaults.wake_fellow_workers),
        linear_require_status_and_basis=_bool(
            raw, "linear_require_status_and_basis", defaults.linear_require_status_and_basis
        ),
        pr_issue_in_title_or_branch=_bool(raw, "pr_issue_in_title_or_branch", defaults.pr_issue_in_title_or_branch),
        issue_no_project_recheck_minutes=_non_negative_int(
            raw, "issue_no_project_recheck_minutes", defaults.issue_no_project_recheck_minutes
        ),
        grooming_states=tuple(s.lower() for s in _str_list(raw, "grooming_states", defaults.grooming_states)),
        ready_states=tuple(s.lower() for s in _str_list(raw, "ready_states", defaults.ready_states)),
        ready_handoff_days=_positive(raw, "ready_handoff_days", defaults.ready_handoff_days),
        grooming_bot=_str(raw, "grooming_bot", defaults.grooming_bot).strip(),
        grooming_questions_re=_questions_regex(raw, "grooming_questions_re", defaults.grooming_questions_re),
        dashboard_port=_int(raw, "dashboard_port", defaults.dashboard_port),
        guild_workspace=_str(raw, "guild_workspace", defaults.guild_workspace),
        pages_dir=_str(raw, "pages_dir", defaults.pages_dir),
        disk_folders=_str_list(raw, "disk_folders", defaults.disk_folders),
        spend_file=_str(raw, "spend_file", defaults.spend_file),
        subscriptions=tuple(map_table_to_subscription(t) for t in _tables(raw, "subscriptions")),
        usage_hosts=tuple(map_table_to_usage_host(t) for t in _tables(raw, "usage_hosts")),
        review_generated_files=_str_list(raw, "review_generated_files", defaults.review_generated_files),
        review_python_paths=_str_list(raw, "review_python_paths", defaults.review_python_paths),
        overlay_dir=_str(raw, "overlay_dir", defaults.overlay_dir),
        host_sync_dirs=_str_list(raw, "host_sync_dirs", defaults.host_sync_dirs),
        people_dir=_str(raw, "people_dir", defaults.people_dir),
        lead_tool_calls_without_worker=int(
            _non_negative(raw, "lead_tool_calls_without_worker", defaults.lead_tool_calls_without_worker)
        ),
        batch_count=_positive(raw, "batch_count", defaults.batch_count),
        batch_age_min=_batch_minutes(raw, "batch_age_min", defaults.batch_age_min),
        batch_on_age_min=_batch_minutes(raw, "batch_on_age_min", defaults.batch_on_age_min),
        shadow_filter=_bool(raw, "shadow_filter", defaults.shadow_filter),
        shadow_filter_url=_str(raw, "shadow_filter_url", defaults.shadow_filter_url),
        shadow_filter_threshold=_fraction(raw, "shadow_filter_threshold", defaults.shadow_filter_threshold),
        shadow_filter_key_file=_str(raw, "shadow_filter_key_file", defaults.shadow_filter_key_file),
        shadow_filter_refusal_phrases=_str_list(
            raw, "shadow_filter_refusal_phrases", defaults.shadow_filter_refusal_phrases
        ),
        ask_autoclose_decision=_str(raw, "ask_autoclose_decision", defaults.ask_autoclose_decision),
        verifier_lead=_str(raw, "verifier_lead", defaults.verifier_lead).strip().lower(),
        doc_screen=_bool(raw, "doc_screen", defaults.doc_screen),
        doc_format_trial_prs=_str_list(raw, "doc_format_trial_prs", defaults.doc_format_trial_prs),
        auto_merge=_choice(raw, "auto_merge", defaults.auto_merge, AUTO_MERGE_MODES),
        auto_merge_decision=_str(raw, "auto_merge_decision", defaults.auto_merge_decision),
        auto_merge_failures_to=_str(raw, "auto_merge_failures_to", defaults.auto_merge_failures_to),
    )
    autonomy, autonomy_repos = map_table_to_autonomy(raw.get("autonomy", {}))
    if "auto_merge" in autonomy:
        config = replace(config, auto_merge=autonomy.pop("auto_merge"))
    config = replace(config, autonomy=MappingProxyType(autonomy), autonomy_repos=MappingProxyType(autonomy_repos))
    named = [w for w in config.watchers if w.name == config.worker_host_watcher]
    if config.worker_host_watcher and len(named) != 1:
        raise ValueError(f"worker_host_watcher {config.worker_host_watcher!r} must name exactly one [[watchers]] entry")
    return config


def _autonomy_settings(table: object, name: str, allowed: tuple[str, ...]) -> dict[str, str]:
    if not isinstance(table, dict):
        raise ValueError(f"{name} must be a table")
    settings: dict[str, str] = {}
    for key, value in cast(dict[str, object], table).items():
        if key not in allowed:
            raise ValueError(f"{name}.{key} is not a key; allowed keys: {', '.join(allowed)}")
        if value not in AUTONOMY_CHOICES[key]:
            raise ValueError(f"{name}.{key} must be one of {', '.join(AUTONOMY_CHOICES[key])}")
        settings[key] = str(value)
    return settings


def map_table_to_autonomy(table: object) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    if not isinstance(table, dict):
        raise ValueError("autonomy must be a table")
    body = {k: v for k, v in cast(dict[str, object], table).items() if k != "repo"}
    settings = _autonomy_settings(body, "autonomy", (*AUTONOMY_CHOICES, "repo"))
    repos = cast(dict[str, object], table).get("repo", {})
    if not isinstance(repos, dict):
        raise ValueError("autonomy.repo must be a table of repos")
    by_repo: dict[str, dict[str, str]] = {}
    for repo, t in cast(dict[str, object], repos).items():
        if str(repo).casefold() in by_repo:
            raise ValueError(f'autonomy.repo."{repo}" names a repo already set (GitHub ignores case)')
        by_repo[str(repo).casefold()] = _autonomy_settings(t, f'autonomy.repo."{repo}"', AUTONOMY_REPO_KEYS)
    return settings, by_repo


def _weekday_or_none(raw: dict[str, object], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 6:
        raise ValueError(f"{key} must be a weekday from 0 (Monday) to 6 (Sunday)")
    return value


def _dream_hour(raw: dict[str, object]) -> int:
    value = _int(raw, "dream_hour", Config.dream_hour)
    if not 0 <= value < NIGHT_ENDS_HOUR:
        raise ValueError(f"dream_hour must be an hour from 0 to {NIGHT_ENDS_HOUR - 1}: the night ends at noon")
    return value


def _int(raw: dict[str, object], key: str, default: int) -> int:
    value = raw.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{key} must be an integer")
    return value


def _non_negative_int(raw: dict[str, object], key: str, default: int) -> int:
    value = _int(raw, key, default)
    if value < 0:
        raise ValueError(f"{key} must be at least 0")
    return value


def _positive(raw: dict[str, object], key: str, default: int) -> int:
    value = _int(raw, key, default)
    if value < 1:
        raise ValueError(f"{key} must be at least 1")
    return value


BATCH_MAX_MIN = 1440.0


def _batch_minutes(raw: dict[str, object], key: str, default: float) -> float:
    value = _non_negative(raw, key, default)
    if not math.isfinite(value) or value > BATCH_MAX_MIN:
        raise ValueError(f"{key} must be at most {BATCH_MAX_MIN:g} minutes")
    return value


def _non_negative(raw: dict[str, object], key: str, default: float) -> float:
    value = raw.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{key} must be a number of at least 0")
    return float(value)


def _fraction(raw: dict[str, object], key: str, default: float) -> float:
    value = raw.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
        raise ValueError(f"{key} must be a number from 0 to 1")
    return float(value)


def _choice(raw: dict[str, object], key: str, default: str, choices: tuple[str, ...]) -> str:
    value = _str(raw, key, default)
    if value not in choices:
        raise ValueError(f"{key} must be one of {', '.join(choices)}")
    return value


def _bool(raw: dict[str, object], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _questions_regex(raw: dict[str, object], key: str, default: str) -> str:
    pattern = _str(raw, key, default)
    try:
        groups = re.compile(pattern).groups
    except re.error as exc:
        raise ValueError(f"{key} is not a valid regular expression: {exc}") from None
    if pattern and groups < 1:
        raise ValueError(f"{key} must capture the number of questions as its group 1")
    return pattern


def _str(raw: dict[str, object], key: str, default: str) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _str_list(raw: dict[str, object], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = raw.get(key, list(default))
    items = cast(list[object], value) if isinstance(value, list) else None
    if items is None or not all(isinstance(v, str) and v for v in items):
        raise ValueError(f"{key} must be a list of non-empty strings")
    return tuple(str(v) for v in items)


def _time_or_none(raw: dict[str, object], key: str) -> int | None:
    value = _str(raw, key, "")
    if not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise ValueError(f"{key} must be a time with its zone, like 2026-01-31T09:00:00Z")
    return int(at.timestamp() * 1000)


def _zone(raw: dict[str, object], key: str, default: str) -> str:
    value = _str(raw, key, default)
    if value:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"{key} must be an IANA time zone like Europe/Berlin") from None
    return value


def _weekdays(raw: dict[str, object], key: str, default: tuple[int, ...]) -> tuple[int, ...]:
    value = raw.get(key, list(default))
    items = cast(list[object], value) if isinstance(value, list) else None
    if items is None or not all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 6 for v in items):
        raise ValueError(f"{key} must be a list of weekday numbers, 0 (Monday) to 6")
    return tuple(cast(list[int], items))


def _str_table(raw: dict[str, object], key: str) -> dict[str, str]:
    value = raw.get(key, {})
    table = cast(dict[str, object], value) if isinstance(value, dict) else None
    if table is None or not all(isinstance(v, str) for v in table.values()):
        raise ValueError(f"{key} must be a table of strings")
    return {k: str(v) for k, v in table.items()}


def map_table_to_setup_scripts(table: dict[str, str]) -> tuple[tuple[str, str], ...]:
    for repo, script in table.items():
        parts = Path(script).parts
        if "/" not in repo or not parts or Path(script).is_absolute() or ".." in parts:
            raise ValueError(f"review_setup_scripts.{repo} must map owner/repo to a path inside the repo")
    return tuple(table.items())


def map_table_to_worker_path_map(table: dict[str, str]) -> dict[str, str]:
    for local, remote in table.items():
        if not local or not remote.startswith("/") or ".." in Path(remote).parts:
            raise ValueError(f"worker_path_map.{local} must map a local path to an absolute path on the worker host")
    return table


def map_table_to_mention_people(table: dict[str, str]) -> tuple[tuple[str, str], ...]:
    for name, slack_id in table.items():
        if not re.fullmatch(r"[UW][A-Z0-9]{6,}", slack_id):
            raise ValueError(f"review_mention_people.{name} must be a Slack user id like U01AB2CD3EF")
    return tuple(table.items())


def _tables(raw: dict[str, object], key: str) -> list[dict[str, object]]:
    value = raw.get(key, [])
    items = cast(list[object], value) if isinstance(value, list) else None
    if items is None or not all(isinstance(i, dict) for i in items):
        raise ValueError(f"{key} must be an array of tables ([[{key}]])")
    return [cast(dict[str, object], i) for i in items]


def map_table_to_remote(table: dict[str, object]) -> Remote:
    raw_aliases = table.get("aliases", [])
    aliases = cast(list[object], raw_aliases) if isinstance(raw_aliases, list) else None
    if aliases is None or not all(isinstance(a, str) for a in aliases):
        raise ValueError("remotes.aliases must be a list of strings")
    return Remote(
        name=_str(table, "name", ""),
        ssh=_str(table, "ssh", ""),
        aliases=tuple(str(a) for a in aliases),
        share_tabs=_bool(table, "share_tabs", False),
    )


def map_table_to_subscription(table: dict[str, object]) -> Subscription:
    label, kind, account, plan = (_str(table, key, "").strip() for key in ("label", "kind", "account", "plan"))
    if not label or kind not in ("claude", "codex") or (kind == "claude" and not account):
        raise ValueError('each [[subscriptions]] needs a label and a kind, "claude" (with an account) or "codex"')
    return Subscription(label=label, kind=kind, account=account, plan=plan)


def map_table_to_usage_host(table: dict[str, object]) -> UsageHost:
    name, ssh, label, status_file = (_str(table, key, "").strip() for key in ("name", "ssh", "label", "status_file"))
    if not name or not ssh:
        raise ValueError("each [[usage_hosts]] needs a name and an ssh host")
    return UsageHost(name=name, ssh=ssh, label=label, status_file=status_file)


def map_table_to_watcher(table: dict[str, object]) -> Watcher:
    path = _str(table, "path", "")
    if not path or "\0" in path or "\n" in path:
        raise ValueError("each [[watchers]] needs a path")
    return Watcher(path=path, name=_str(table, "name", ""), alert_to=_str(table, "alert_to", "").strip())


def map_table_to_restricted_path(table: dict[str, object]) -> RestrictedPath:
    path, label, owner = (_str(table, key, "").strip() for key in ("path", "label", "owner"))
    # Git names files as services/pricing/x.py: never ./services or services//pricing.
    normal = PurePosixPath(path).as_posix().strip("/")
    if normal in ("", ".") or not label or not owner or path.startswith("/") or ".." in normal.split("/"):
        raise ValueError("each [[restricted_paths]] needs a repo-relative path, a label and an owner")
    return RestrictedPath(
        path=normal + "/" if path.endswith("/") else normal,
        label=label,
        owner=owner,
        refusal=_str(table, "refusal", "").strip(),
    )


def map_table_to_link(table: dict[str, object]) -> PageLink:
    name, url = _str(table, "name", "").strip(), _str(table, "url", "").strip()
    if not name or not url.startswith(("https://", "http://")):
        raise ValueError("each [[links]] needs a name and an http(s) url")
    return PageLink(name=name, url=url)
