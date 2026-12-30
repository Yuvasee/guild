import sqlite3
import sys
import time
import traceback
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path

from bridge.errlog import log_error, log_slow

MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE surfaces (
        surface TEXT PRIMARY KEY,
        agterm_session TEXT,
        agterm_workspace TEXT,
        tab_name TEXT,
        workspace_name TEXT,
        handle TEXT UNIQUE,
        handle_explicit INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL
    );
    CREATE TABLE instances (
        instance_id TEXT PRIMARY KEY,
        agent TEXT NOT NULL DEFAULT 'claude',
        pid INTEGER NOT NULL,
        proc_start_ms INTEGER NOT NULL,
        conversation_id TEXT,
        surface TEXT REFERENCES surfaces(surface),
        kind TEXT,
        peer_name TEXT,
        cwd TEXT,
        repo_root TEXT,
        repo TEXT,
        branch TEXT,
        status TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('active', 'idle', 'ended')),
        first_seen_at INTEGER NOT NULL,
        last_observed_at INTEGER NOT NULL,
        last_activity_at INTEGER,
        last_event_ns INTEGER NOT NULL DEFAULT 0,
        ended_at INTEGER,
        restore_command TEXT,
        restore_pinned_at INTEGER
    );
    CREATE INDEX instances_live ON instances(ended_at, pid);
    CREATE TABLE conversations (
        conversation_id TEXT PRIMARY KEY,
        instance_id TEXT REFERENCES instances(instance_id),
        start_source TEXT,
        transcript_path TEXT,
        focus TEXT,
        focus_at INTEGER,
        focus_nudged_at INTEGER,
        last_prompt TEXT,
        last_reply TEXT,
        turns INTEGER NOT NULL DEFAULT 0,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL
    );
    CREATE TABLE refs (
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
        ref TEXT NOT NULL,
        source TEXT NOT NULL,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL,
        last_turn INTEGER NOT NULL,
        hits INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (conversation_id, ref)
    );
    CREATE TABLE hook_runs (
        id INTEGER PRIMARY KEY,
        at INTEGER NOT NULL,
        event TEXT NOT NULL,
        instance_id TEXT,
        duration_us INTEGER NOT NULL,
        outcome TEXT NOT NULL
    );
    """,
    """
    ALTER TABLE instances ADD COLUMN version TEXT;
    ALTER TABLE conversations ADD COLUMN last_prompt_id TEXT;
    """,
    """
    ALTER TABLE instances ADD COLUMN peer_messaging INTEGER;
    ALTER TABLE conversations ADD COLUMN obligations_reminded_at INTEGER;
    CREATE TABLE messages (
        id INTEGER PRIMARY KEY,
        created_at INTEGER NOT NULL,
        from_conversation TEXT NOT NULL,
        from_handle TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('info', 'request', 'reply')),
        thread_id INTEGER,
        reply_to INTEGER REFERENCES messages(id),
        body TEXT NOT NULL,
        respond_by INTEGER,
        cancelled_at INTEGER
    );
    CREATE INDEX messages_thread ON messages(thread_id);
    CREATE TABLE message_recipients (
        message_id INTEGER NOT NULL REFERENCES messages(id),
        conversation_id TEXT NOT NULL,
        handle TEXT NOT NULL,
        offered_at INTEGER,
        offer_count INTEGER NOT NULL DEFAULT 0,
        acked_at INTEGER,
        done_at INTEGER,
        declined_at INTEGER,
        PRIMARY KEY (message_id, conversation_id)
    );
    CREATE INDEX message_recipients_open ON message_recipients(conversation_id, done_at, declined_at);
    CREATE TABLE claims (
        resource TEXT PRIMARY KEY,
        alias TEXT UNIQUE,
        token TEXT NOT NULL,
        holder_conversation TEXT NOT NULL,
        holder_handle TEXT NOT NULL,
        reason TEXT,
        acquired_at INTEGER NOT NULL,
        renewed_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL
    );
    CREATE TABLE user_items (
        id INTEGER PRIMARY KEY,
        created_at INTEGER NOT NULL,
        from_conversation TEXT,
        from_handle TEXT,
        severity TEXT NOT NULL CHECK (severity IN ('info', 'action', 'blocker')),
        text TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('agent', 'overdue', 'claim')),
        message_id INTEGER REFERENCES messages(id),
        resolved_at INTEGER
    );
    """,
    """
    CREATE TABLE seen_prompts (
        conversation_id TEXT NOT NULL,
        prompt_id TEXT NOT NULL,
        at INTEGER NOT NULL,
        PRIMARY KEY (conversation_id, prompt_id)
    );
    """,
    """
    ALTER TABLE instances ADD COLUMN attention TEXT;
    ALTER TABLE instances ADD COLUMN attention_at INTEGER;
    """,
    """
    ALTER TABLE conversations ADD COLUMN backfilled_at INTEGER;
    """,
    """
    CREATE TABLE enrichment (
        ref TEXT PRIMARY KEY,
        data TEXT,
        fetched_at INTEGER NOT NULL,
        error TEXT
    );
    """,
    """
    ALTER TABLE enrichment ADD COLUMN ok_at INTEGER;
    UPDATE enrichment SET ok_at = fetched_at WHERE error IS NULL;
    """,
    """
    CREATE TABLE remote_hosts (
        host TEXT PRIMARY KEY,
        ok_at INTEGER,
        error TEXT,
        error_since INTEGER
    );
    CREATE TABLE remote_sessions (
        host TEXT NOT NULL,
        key TEXT NOT NULL,
        data TEXT NOT NULL,
        observed_at INTEGER NOT NULL,
        activity_at INTEGER,
        PRIMARY KEY (host, key)
    );
    CREATE TABLE remote_refs (
        host TEXT NOT NULL,
        key TEXT NOT NULL,
        ref TEXT NOT NULL,
        PRIMARY KEY (host, key, ref)
    );
    """,
    """
    CREATE TABLE transcript_scans (
        conversation_id TEXT PRIMARY KEY,
        offset INTEGER NOT NULL
    );
    CREATE TABLE remote_drivers (
        conversation_id TEXT NOT NULL,
        host TEXT NOT NULL,
        session TEXT NOT NULL,
        last_seen_at INTEGER NOT NULL,
        PRIMARY KEY (conversation_id, host, session)
    );
    """,
    # Links were stamped with scan time; rescanning stamps them with when each command actually ran.
    """
    DELETE FROM transcript_scans;
    DELETE FROM remote_drivers;
    """,
    # The ssh/tmux parser learned more forms and dropped false ones; rescan.
    """
    DELETE FROM transcript_scans;
    DELETE FROM remote_drivers;
    """,
    """
    DELETE FROM transcript_scans;
    DELETE FROM remote_drivers;
    """,
    # First scans now read PR links from whole transcripts.
    """
    DELETE FROM transcript_scans;
    """,
    # PR links show while the PR is open; their turn must not make old merged ones look recent.
    """
    UPDATE refs SET last_turn = -1 WHERE source = 'pr-link';
    """,
    """
    UPDATE refs SET last_turn = -1000000000 WHERE source = 'pr-link' AND last_turn = -1;
    """,
    """
    ALTER TABLE conversations ADD COLUMN context_tokens INTEGER;
    ALTER TABLE conversations ADD COLUMN compact_warned_at INTEGER;
    CREATE TABLE keep_notes (
        conversation_id TEXT PRIMARY KEY,
        text TEXT NOT NULL,
        saved_at INTEGER NOT NULL
    );
    """,
    """
    ALTER TABLE conversations ADD COLUMN compact_phase TEXT;
    """,
    """
    ALTER TABLE user_items ADD COLUMN kind TEXT;
    ALTER TABLE user_items ADD COLUMN body TEXT;
    ALTER TABLE user_items ADD COLUMN links TEXT;
    ALTER TABLE user_items ADD COLUMN options TEXT;
    ALTER TABLE user_items ADD COLUMN answer TEXT;
    ALTER TABLE user_items ADD COLUMN answered_at INTEGER;
    ALTER TABLE messages ADD COLUMN board INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE messages ADD COLUMN topic TEXT;
    UPDATE user_items
    SET kind = CASE severity WHEN 'blocker' THEN 'blocked' WHEN 'action' THEN 'decision' ELSE 'insight' END;
    """,
    """
    CREATE TABLE handle_aliases (
        handle TEXT PRIMARY KEY,
        surface TEXT NOT NULL,
        retired_at INTEGER NOT NULL
    );
    """,
    """
    ALTER TABLE surfaces ADD COLUMN named_for TEXT;
    UPDATE surfaces SET named_for = (
        SELECT i.conversation_id FROM instances i WHERE i.surface = surfaces.surface AND i.ended_at IS NULL
        ORDER BY i.proc_start_ms DESC LIMIT 1
    );
    """,
    """
    CREATE TABLE leads (
        name TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        scope TEXT NOT NULL,
        linear_refs TEXT NOT NULL,
        tint TEXT NOT NULL,
        alias TEXT,
        surface TEXT UNIQUE,
        workspace_id TEXT,
        previous_handle TEXT,
        previous_handle_explicit INTEGER NOT NULL DEFAULT 0,
        previous_tab_name TEXT,
        previous_workspace TEXT,
        previous_context TEXT,
        role_seen_conversation TEXT,
        created_at INTEGER NOT NULL,
        retired_at INTEGER
    );
    """,
    """
    ALTER TABLE leads ADD COLUMN label TEXT;
    ALTER TABLE surfaces ADD COLUMN needs_english_name INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE user_items ADD COLUMN answered_by TEXT;
    ALTER TABLE message_recipients ADD COLUMN delivery_failed_at INTEGER;
    ALTER TABLE message_recipients ADD COLUMN delivery_retried_at INTEGER;
    ALTER TABLE messages ADD COLUMN post_type TEXT;
    ALTER TABLE messages ADD COLUMN thread_key TEXT;
    ALTER TABLE messages ADD COLUMN link TEXT;
    ALTER TABLE messages ADD COLUMN agent_hops INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE messages ADD COLUMN paused INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE claims ADD COLUMN reminded_at INTEGER;
    CREATE INDEX messages_thread_key ON messages (thread_key) WHERE thread_key IS NOT NULL;
    CREATE TABLE claim_log (
        id INTEGER PRIMARY KEY,
        resource TEXT NOT NULL,
        holder_conversation TEXT NOT NULL,
        holder_handle TEXT,
        reason TEXT,
        taken_at INTEGER NOT NULL,
        ended_at INTEGER,
        end_kind TEXT
    );
    CREATE INDEX claim_log_open ON claim_log (resource) WHERE ended_at IS NULL;
    INSERT INTO claim_log (resource, holder_conversation, holder_handle, reason, taken_at)
    SELECT resource, holder_conversation, holder_handle, reason, acquired_at FROM claims;
    CREATE TABLE signal_posts (
        key TEXT PRIMARY KEY,
        message_id INTEGER NOT NULL,
        posted_at INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE blocked_notices (
        agterm_session TEXT PRIMARY KEY,
        first_seen_at INTEGER NOT NULL,
        notified_at INTEGER
    );
    """,
    """
    CREATE TABLE tab_parents (
        agterm_session TEXT PRIMARY KEY,
        parent_session TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE closed_workers (
        id INTEGER PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        tab_name TEXT NOT NULL,
        parent_handle TEXT NOT NULL,
        resume_command TEXT NOT NULL,
        closed_at INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE lead_work (
        lead TEXT NOT NULL REFERENCES leads(name),
        name TEXT NOT NULL COLLATE NOCASE,
        refs TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        done_at INTEGER,
        PRIMARY KEY (lead, name)
    );
    CREATE TABLE remote_runs (
        host TEXT NOT NULL,
        tmux TEXT NOT NULL,
        tmux_id TEXT NOT NULL,
        pane TEXT NOT NULL,
        label TEXT NOT NULL,
        started_at INTEGER,
        PRIMARY KEY (host, tmux_id, pane)
    );
    """,
    """
    CREATE TABLE review_prs (
        ref TEXT PRIMARY KEY,
        repo TEXT NOT NULL,
        number INTEGER NOT NULL,
        title TEXT NOT NULL,
        url TEXT NOT NULL,
        draft INTEGER NOT NULL,
        head TEXT NOT NULL,
        head_oid TEXT NOT NULL,
        base TEXT NOT NULL,
        stack_parent TEXT,
        loc INTEGER NOT NULL,
        checks TEXT,
        requested INTEGER NOT NULL DEFAULT 0,
        approved_by TEXT NOT NULL DEFAULT '[]',
        merge_state TEXT,
        in_merge_queue INTEGER NOT NULL DEFAULT 0,
        commit_oids TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL,
        first_seen_at INTEGER NOT NULL,
        fetched_at INTEGER NOT NULL,
        closed_at INTEGER,
        comments_read_for TEXT,
        reviewed_at INTEGER,
        reviewed_by TEXT,
        reviewed_oid TEXT,
        sentence TEXT,
        sentence_by TEXT,
        sentence_at INTEGER,
        sentence_asked_at INTEGER,
        post_state TEXT,
        post_detail TEXT,
        post_link TEXT,
        post_at INTEGER,
        post_started_at INTEGER,
        reviewers_told_at INTEGER,
        doc_asked_at INTEGER,
        doc_file TEXT,
        doc_oid TEXT,
        doc_at INTEGER,
        wt_path TEXT,
        wt_oid TEXT,
        wt_state TEXT,
        wt_detail TEXT,
        wt_at INTEGER
    );
    CREATE TABLE review_heads (
        ref TEXT NOT NULL,
        oid TEXT NOT NULL,
        committed_at INTEGER NOT NULL,
        PRIMARY KEY (ref, oid)
    );
    CREATE TABLE review_comments (
        ref TEXT NOT NULL,
        comment_id TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        body TEXT NOT NULL,
        url TEXT NOT NULL,
        parent_id TEXT,
        parent_author TEXT,
        verdict TEXT,
        reason TEXT,
        told_at INTEGER,
        PRIMARY KEY (ref, comment_id)
    );
    CREATE TABLE review_agent_marks (
        id INTEGER PRIMARY KEY,
        at INTEGER NOT NULL,
        conversation_id TEXT NOT NULL,
        repo TEXT,
        number INTEGER,
        command TEXT NOT NULL
    );
    CREATE INDEX review_agent_marks_at ON review_agent_marks (at);
    CREATE TABLE review_poll (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        ok_at INTEGER,
        error TEXT,
        error_at INTEGER
    );
    """,
    """
    ALTER TABLE review_prs ADD COLUMN ready_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN ready_by TEXT;
    """,
    """
    ALTER TABLE user_items ADD COLUMN urgent INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE user_items ADD COLUMN notified_at INTEGER;
    ALTER TABLE user_items ADD COLUMN answer_message_id INTEGER;
    ALTER TABLE user_items ADD COLUMN answer_dismissed_at INTEGER;
    ALTER TABLE message_recipients ADD COLUMN typing_started_at INTEGER;
    CREATE TABLE project_priority (
        position INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        issue_keys TEXT NOT NULL,
        set_at INTEGER NOT NULL,
        set_by TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE night_runs (
        id TEXT PRIMARY KEY,
        lead TEXT NOT NULL,
        issue TEXT NOT NULL,
        branch TEXT NOT NULL,
        session TEXT NOT NULL,
        contract TEXT NOT NULL,
        host TEXT NOT NULL,
        state TEXT NOT NULL,
        note TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        lead_message_id INTEGER,
        board_message_id INTEGER
    );
    CREATE UNIQUE INDEX night_runs_open_issue ON night_runs (issue) WHERE state NOT IN ('failed', 'stopped');
    CREATE UNIQUE INDEX night_runs_open_branch ON night_runs (branch) WHERE state NOT IN ('failed', 'stopped');
    """,
    """
    ALTER TABLE review_prs ADD COLUMN others_reviewed INTEGER;
    """,
    """
    CREATE TABLE assistant_role (
        surface TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL
    );
    """,
    """
    ALTER TABLE night_runs ADD COLUMN repo TEXT;
    """,
    """
    ALTER TABLE conversations ADD COLUMN compacted_at INTEGER;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN post_seen_at INTEGER;
    CREATE TABLE slack_read (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        mode TEXT,
        last_ts TEXT,
        walk_latest TEXT,
        walk_newest TEXT,
        search_after INTEGER,
        search_cursor TEXT,
        started_at INTEGER,
        finished_at INTEGER,
        ok_at INTEGER,
        error TEXT,
        error_at INTEGER
    );
    CREATE TABLE review_slack_posts (
        repo TEXT NOT NULL,
        number INTEGER NOT NULL,
        ts TEXT NOT NULL,
        link TEXT,
        seen_at INTEGER NOT NULL,
        PRIMARY KEY (repo, number)
    );
    """,
    """
    CREATE TABLE review_branch_writes (
        conversation_id TEXT NOT NULL,
        branch TEXT NOT NULL,
        at INTEGER NOT NULL,
        PRIMARY KEY (conversation_id, branch)
    );
    """,
    """
    ALTER TABLE review_comments ADD COLUMN author TEXT;
    ALTER TABLE review_comments ADD COLUMN state TEXT;
    ALTER TABLE review_comments ADD COLUMN commit_id TEXT;
    ALTER TABLE review_prs ADD COLUMN open_threads INTEGER;
    ALTER TABLE review_prs ADD COLUMN others_from INTEGER;
    UPDATE review_prs SET others_from = CAST(strftime('%s', 'now') AS INTEGER) * 1000;
    UPDATE review_prs SET comments_read_for = NULL WHERE closed_at IS NULL;
    ALTER TABLE review_comments ADD COLUMN review_id TEXT;
    ALTER TABLE review_comments ADD COLUMN quiet INTEGER;
    UPDATE review_comments SET verdict = NULL, reason = NULL, quiet = 1
    WHERE verdict = 'unclear' AND told_at IS NULL AND ref IN (SELECT ref FROM review_prs WHERE closed_at IS NULL);
    UPDATE review_prs SET wt_state = 'detached' WHERE wt_path IS NOT NULL AND closed_at IS NULL;
    ALTER TABLE review_prs ADD COLUMN doc_head TEXT;
    ALTER TABLE review_prs ADD COLUMN doc_update_for TEXT;
    ALTER TABLE review_prs ADD COLUMN doc_update_at INTEGER;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN post_direct INTEGER;
    ALTER TABLE review_prs ADD COLUMN post_mentions TEXT;
    UPDATE review_prs SET sentence_asked_at = NULL WHERE sentence IS NOT NULL;
    UPDATE review_comments SET verdict = NULL, reason = NULL, quiet = 1
    WHERE verdict = 'unclear' AND told_at IS NULL AND ref IN (SELECT ref FROM review_prs WHERE closed_at IS NULL);
    ALTER TABLE review_comments ADD COLUMN owner_asked_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN cleanup_told_at INTEGER;
    UPDATE review_prs SET cleanup_told_at = closed_at WHERE closed_at IS NOT NULL AND wt_path IS NULL;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN draft_asked_at INTEGER;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN conflict_asked_oid TEXT;
    ALTER TABLE review_prs ADD COLUMN conflict_asked_at INTEGER;
    ALTER TABLE review_poll ADD COLUMN conflicts_checked_at INTEGER;
    """,
    """
    ALTER TABLE slack_read ADD COLUMN failures INTEGER;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN his_open_threads INTEGER;
    ALTER TABLE review_prs ADD COLUMN merge_block TEXT;
    ALTER TABLE message_recipients ADD COLUMN draft_told_at INTEGER;
    """,
    """
    ALTER TABLE message_recipients ADD COLUMN stuck_at INTEGER;
    CREATE TABLE undelivered_tabs (
        conversation_id TEXT PRIMARY KEY,
        handle TEXT NOT NULL,
        surface TEXT,
        oldest_message_id INTEGER NOT NULL,
        started_at INTEGER NOT NULL,
        told_at INTEGER,
        detail TEXT
    );
    """,
    """
    ALTER TABLE review_prs ADD COLUMN his_threads TEXT;
    ALTER TABLE review_prs ADD COLUMN threads_key TEXT;
    ALTER TABLE review_prs ADD COLUMN threads_read_for TEXT;
    """,
    """
    ALTER TABLE message_recipients ADD COLUMN typing_wanted_at INTEGER;
    UPDATE message_recipients
    SET typing_wanted_at = coalesce(typing_started_at, delivery_failed_at, stuck_at, draft_told_at)
    WHERE coalesce(typing_started_at, delivery_failed_at, stuck_at, draft_told_at) IS NOT NULL;
    """,
    """
    ALTER TABLE conversations ADD COLUMN later_context TEXT;
    """,
    """
    ALTER TABLE message_recipients ADD COLUMN unproven_at INTEGER;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN bot_approved INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE review_prs ADD COLUMN owner_reviewed_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN owner_reviewed_by TEXT;
    ALTER TABLE review_prs ADD COLUMN merge_path TEXT;
    ALTER TABLE review_prs ADD COLUMN merge_told_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN loc_rule INTEGER;
    UPDATE review_prs SET merge_path = 'published' WHERE reviewed_at IS NOT NULL OR post_state = 'external';
    """,
    """
    ALTER TABLE review_prs ADD COLUMN doc_reviews TEXT;
    ALTER TABLE review_prs ADD COLUMN body_reviews TEXT;
    """,
    """
    ALTER TABLE message_recipients ADD COLUMN typing_pid INTEGER;
    ALTER TABLE message_recipients ADD COLUMN typing_pid_start_ms INTEGER;
    """,
    """
    CREATE TABLE asks (
        id INTEGER PRIMARY KEY,
        owner TEXT NOT NULL,
        recorded_by TEXT NOT NULL,
        words TEXT NOT NULL,
        source TEXT NOT NULL,
        refs TEXT NOT NULL DEFAULT '[]',
        state TEXT NOT NULL CHECK (state IN ('open', 'in_progress', 'done_claimed', 'verified', 'closed')),
        claim TEXT,
        claim_by TEXT,
        claim_conversation TEXT,
        claim_role TEXT,
        evidence TEXT,
        evidence_how TEXT,
        evidence_by TEXT,
        closed_how TEXT CHECK (closed_how IN ('auto', 'owner', 'assistant')),
        reopen_why TEXT,
        created_at INTEGER NOT NULL,
        started_at INTEGER,
        done_at INTEGER,
        verified_at INTEGER,
        closed_at INTEGER,
        reopened_at INTEGER,
        updated_at INTEGER NOT NULL,
        last_nag_at INTEGER
    );
    CREATE INDEX asks_live ON asks (state, owner) WHERE state != 'closed';
    CREATE TABLE ask_events (
        id INTEGER PRIMARY KEY,
        ask_id INTEGER NOT NULL REFERENCES asks(id),
        at INTEGER NOT NULL,
        by TEXT NOT NULL,
        state TEXT,
        note TEXT
    );
    CREATE INDEX ask_events_ask ON ask_events (ask_id, at);
    """,
    """
    ALTER TABLE review_prs ADD COLUMN post_comment TEXT;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN depends_on TEXT;
    """,
    """
    ALTER TABLE asks ADD COLUMN wait_on TEXT CHECK (wait_on IN ('owner', 'approval', 'release', 'verifier'));
    ALTER TABLE asks ADD COLUMN wait_why TEXT;
    ALTER TABLE asks ADD COLUMN wait_by TEXT;
    ALTER TABLE asks ADD COLUMN wait_at INTEGER;
    """,
    """
    ALTER TABLE asks ADD COLUMN wait_until INTEGER;
    """,
    """
    ALTER TABLE user_items ADD COLUMN resolved_why TEXT;
    ALTER TABLE user_items ADD COLUMN auto_resolve_off INTEGER NOT NULL DEFAULT 0;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN held_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN held_by TEXT;
    ALTER TABLE review_prs ADD COLUMN held_why TEXT;
    """,
    """
    ALTER TABLE leads ADD COLUMN domains TEXT NOT NULL DEFAULT '[]';
    CREATE TABLE owner_presence (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        owner_off_at INTEGER,
        owner_off_by TEXT,
        owner_on_at INTEGER,
        owner_on_by TEXT
    );
    CREATE TABLE capacity_signals (
        lead TEXT PRIMARY KEY,
        reason_key TEXT NOT NULL,
        sent_at INTEGER NOT NULL,
        message_id INTEGER
    );
    """,
    """
    ALTER TABLE review_prs ADD COLUMN backport_key TEXT;
    ALTER TABLE review_prs ADD COLUMN backport_waived INTEGER;
    ALTER TABLE review_prs ADD COLUMN backport_reason TEXT;
    ALTER TABLE review_prs ADD COLUMN backport_at INTEGER;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN approval_waived_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN approval_waived_by TEXT;
    ALTER TABLE review_prs ADD COLUMN approval_waived_decision INTEGER;
    """,
    """
    CREATE TABLE pins (
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('cmd', 'link', 'note')),
        body TEXT NOT NULL,
        source TEXT,
        pinned_by TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        archived_at INTEGER,
        archived_by TEXT
    );
    CREATE INDEX pins_live ON pins (created_at) WHERE archived_at IS NULL;
    """,
    """
    CREATE TABLE pages (
        slug TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        source_dir TEXT NOT NULL,
        artifact_url TEXT,
        shared INTEGER NOT NULL DEFAULT 0,
        created_by TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        archived_at INTEGER
    );
    """,
    """
    CREATE TABLE stray_workers (
        agterm_session TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        parent_session TEXT NOT NULL,
        notified_at INTEGER
    );
    CREATE TABLE closed_workers_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL,
        tab_name TEXT NOT NULL,
        parent_handle TEXT NOT NULL,
        resume_command TEXT NOT NULL,
        closed_at INTEGER NOT NULL,
        parent_session TEXT,
        parent_lead TEXT,
        reopened_at INTEGER,
        reopened_tab TEXT
    );
    INSERT INTO closed_workers_new (id, conversation_id, tab_name, parent_handle, resume_command, closed_at)
    SELECT id, conversation_id, tab_name, parent_handle, resume_command, closed_at FROM closed_workers;
    DROP TABLE closed_workers;
    ALTER TABLE closed_workers_new RENAME TO closed_workers;
    """,
    """
    CREATE TABLE review_merge_oks (
        ref TEXT NOT NULL,
        head_oid TEXT NOT NULL,
        given_by TEXT NOT NULL,
        given_at INTEGER NOT NULL,
        sent_to TEXT NOT NULL,
        no_owner INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        PRIMARY KEY (ref, head_oid)
    );
    """,
    """
    ALTER TABLE asks ADD COLUMN nag_count INTEGER NOT NULL DEFAULT 0;
    UPDATE asks SET nag_count = 1 WHERE last_nag_at IS NOT NULL;
    """,
    # The retry pick runs inside serve's maintenance write lock every tick; without this it reads each tab's mail.
    """
    CREATE INDEX message_recipients_failed ON message_recipients(conversation_id, message_id)
        WHERE delivery_failed_at IS NOT NULL AND acked_at IS NULL AND offered_at IS NULL;
    """,
    # A colleague's comment on our PR: who was told, the lead's call on it, and the owner's choice on a draft reply.
    """
    CREATE TABLE colleague_calls (
        ref TEXT NOT NULL,
        comment_id TEXT NOT NULL,
        owner_handle TEXT,
        owner_lead TEXT,
        call TEXT CHECK (call IN ('small', 'draft')),
        note TEXT,
        draft TEXT,
        called_at INTEGER,
        called_by TEXT,
        called_conversation TEXT,
        item_id INTEGER,
        choice TEXT CHECK (choice IN ('as-is', 'edited', 'himself')),
        reply TEXT,
        chosen_at INTEGER,
        reply_url TEXT,
        reply_error TEXT,
        pushed_while_held_at INTEGER,
        replied_while_held_at INTEGER,
        PRIMARY KEY (ref, comment_id)
    );
    CREATE UNIQUE INDEX colleague_calls_item ON colleague_calls (item_id) WHERE item_id IS NOT NULL;
    """,
    """
    ALTER TABLE conversations ADD COLUMN context_pct INTEGER;
    ALTER TABLE conversations ADD COLUMN context_pct_at INTEGER;
    ALTER TABLE conversations ADD COLUMN context_window INTEGER;
    ALTER TABLE conversations ADD COLUMN context_model TEXT;
    ALTER TABLE conversations ADD COLUMN compact_requested_at INTEGER;
    ALTER TABLE conversations ADD COLUMN compact_request_message INTEGER;
    ALTER TABLE conversations ADD COLUMN context_dead_at INTEGER;
    ALTER TABLE conversations ADD COLUMN context_dead_why TEXT;
    ALTER TABLE conversations ADD COLUMN context_unread_from INTEGER;
    ALTER TABLE conversations ADD COLUMN context_dead_alerted_at INTEGER;
    UPDATE conversations SET compact_requested_at = CAST(strftime('%s', 'now') AS INTEGER) * 1000
        WHERE compact_phase = 'requested';
    """,
    """
    ALTER TABLE review_prs ADD COLUMN usage_missing TEXT;
    ALTER TABLE review_prs ADD COLUMN usage_asked_at INTEGER;
    """,
    "ALTER TABLE message_recipients ADD COLUMN stuck_told_at INTEGER;",
    "ALTER TABLE message_recipients ADD COLUMN failure_logged_at INTEGER;",
    "ALTER TABLE pins ADD COLUMN updated_at INTEGER;",
    "ALTER TABLE leads ADD COLUMN room_parked_until INTEGER;",
    """
    CREATE INDEX instances_conversation ON instances (conversation_id, last_observed_at);
    CREATE INDEX user_items_message ON user_items (message_id) WHERE message_id IS NOT NULL;
    CREATE INDEX messages_kind_due ON messages (kind, respond_by);
    """,
    "ALTER TABLE review_prs ADD COLUMN merge_ok_oid TEXT;",
    """
    ALTER TABLE review_prs ADD COLUMN doc_diff_for TEXT;
    ALTER TABLE review_prs ADD COLUMN doc_diff_commits INTEGER;
    ALTER TABLE review_prs ADD COLUMN doc_diff_lines INTEGER;
    ALTER TABLE review_prs ADD COLUMN doc_diff_cosmetic INTEGER;
    ALTER TABLE review_prs ADD COLUMN doc_update_first_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN doc_update_to TEXT;
    ALTER TABLE review_prs ADD COLUMN doc_escalated_at INTEGER;
    UPDATE review_prs SET doc_update_for = NULL WHERE closed_at IS NULL;
    """,
    "ALTER TABLE review_prs ADD COLUMN bot_cleared INTEGER NOT NULL DEFAULT 0;",
    """
    ALTER TABLE review_prs ADD COLUMN ci_blocked_by TEXT;
    ALTER TABLE review_prs ADD COLUMN ci_blocked_for TEXT;
    """,
    # What the body names that keeps a PR from merging, and the auto-merger's own record: one attempt per head.
    """
    ALTER TABLE review_prs ADD COLUMN named_prs TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE review_prs ADD COLUMN must_merge TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE review_prs ADD COLUMN dep_blockers TEXT;
    ALTER TABLE review_prs ADD COLUMN sibling_waits TEXT;
    ALTER TABLE review_prs ADD COLUMN siblings TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE review_prs ADD COLUMN persist_sandbox INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE review_prs ADD COLUMN sandbox_told_oid TEXT;
    ALTER TABLE review_prs ADD COLUMN auto_merge_oid TEXT;
    ALTER TABLE review_prs ADD COLUMN auto_merge_error TEXT;
    """,
    # A colleague's threads and comments not yet answered on our side: every merge path waits on them.
    """
    ALTER TABLE review_prs ADD COLUMN colleague_threads TEXT;
    ALTER TABLE review_prs ADD COLUMN colleague_comments TEXT;
    """,
    # The last reason its lead was told the PR has no place in the owner's review order, and the review bot's
    # must-fix threads still open.
    """
    ALTER TABLE review_prs ADD COLUMN review_wait_told TEXT;
    ALTER TABLE review_prs ADD COLUMN bot_threads TEXT;
    """,
    # Its branch, title and body name no issue of a configured team.
    """
    ALTER TABLE review_prs ADD COLUMN issue_missing INTEGER NOT NULL DEFAULT 0;
    """,
    # A chunk's about is the longer text beside its name; tab_renamed_at spaces out putting a lead's tab name back.
    """
    ALTER TABLE lead_work ADD COLUMN about TEXT;
    ALTER TABLE leads ADD COLUMN tab_renamed_at INTEGER;
    """,
    # The paths a PR changes (NULL until read) and the PRs its body's Related lines name: of two open PRs changing
    # the same file, the newer must say how they relate.
    """
    ALTER TABLE review_prs ADD COLUMN files TEXT;
    ALTER TABLE review_prs ADD COLUMN related_prs TEXT NOT NULL DEFAULT '[]';
    """,
    # The repo a host worker pushed to, part of the key as one branch name can live in two repos; '' is the writer's
    # own repo.
    """
    CREATE TABLE review_branch_writes_new (
        conversation_id TEXT NOT NULL,
        branch TEXT NOT NULL,
        at INTEGER NOT NULL,
        repo TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (conversation_id, branch, repo)
    );
    INSERT INTO review_branch_writes_new (conversation_id, branch, at)
        SELECT conversation_id, branch, at FROM review_branch_writes;
    DROP TABLE review_branch_writes;
    ALTER TABLE review_branch_writes_new RENAME TO review_branch_writes;
    """,
    # The live lead filter: when it let a delivery to a lead wake its tab, and when it held one back for a batch.
    """
    ALTER TABLE message_recipients ADD COLUMN filter_passed_at INTEGER;
    ALTER TABLE message_recipients ADD COLUMN filter_held_at INTEGER;
    """,
    # A lead took an issue of another lead's project: the owner and the assistant were told, once per issue and taker.
    # Each issue's Linear project as last read, so owner lookups in the review poll need no Linear call.
    """
    CREATE TABLE issue_takes (
        issue TEXT NOT NULL,
        taker TEXT NOT NULL,
        owner TEXT NOT NULL,
        project TEXT NOT NULL,
        at INTEGER NOT NULL,
        PRIMARY KEY (issue, taker)
    );
    CREATE TABLE issue_projects (
        issue TEXT PRIMARY KEY,
        project TEXT,
        fetched_at INTEGER NOT NULL
    );
    """,
    # Siblings come only from a sentence that says so; by sibling ref, the quote of that sentence. Every PR a body
    # named is no longer kept.
    """
    ALTER TABLE review_prs RENAME COLUMN named_prs TO sibling_quotes;
    UPDATE review_prs SET sibling_quotes = '{}';
    """,
    # Answers: a result post names the ask it answers and when the owner opened it. An ask verified before this was
    # never posted, and counts as told so the first batch summary does not list all of them; a result posted more than
    # three days before was never shown either, and counts as OK'd so Answers does not open on a backlog.
    """
    ALTER TABLE user_items ADD COLUMN ask_id INTEGER;
    ALTER TABLE user_items ADD COLUMN opened_at INTEGER;
    ALTER TABLE asks ADD COLUMN question INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE asks ADD COLUMN told_at INTEGER;
    UPDATE asks SET told_at = verified_at WHERE verified_at IS NOT NULL;
    ALTER TABLE conversations ADD COLUMN owner_prompt_at INTEGER;
    UPDATE user_items SET resolved_at = created_at
        WHERE kind IN ('done', 'insight') AND resolved_at IS NULL
          AND created_at < (CAST(strftime('%s', 'now') AS INTEGER) - 3 * 86400) * 1000;
    """,
    # Whether claims work: a claim refused because another live session held it, one taken from a live holder by
    # force, and a PR changed by a session whose team held no claim on it (nudged once per PR and session). lead is
    # the lead the session worked for then, itself if a lead; a tab's parent link is gone once a worker closes.
    """
    CREATE TABLE claim_events (
        id INTEGER PRIMARY KEY,
        at INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('refused', 'forced', 'nudged')),
        resource TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        handle TEXT,
        lead TEXT,
        holder_conversation TEXT,
        holder_handle TEXT,
        holder_lead TEXT
    );
    CREATE INDEX claim_events_at ON claim_events (at);
    CREATE INDEX claim_events_nudged ON claim_events (conversation_id, resource) WHERE kind = 'nudged';
    """,
    # The lead bridge picked to verify a claim (NULL: none fitted, so the assistant verifies it as before), and the
    # conversations that verified it and that set its wait: their locks hold after a lead is retired and its handle
    # gone, so their words are never passed on from a locked tab.
    """
    ALTER TABLE asks ADD COLUMN verifier TEXT;
    ALTER TABLE asks ADD COLUMN evidence_conversation TEXT;
    ALTER TABLE asks ADD COLUMN wait_conversation TEXT;
    """,
    # When the guard last refused a merge of this PR for deleting the sandbox its body asks to keep, and to which
    # conversation for which head ('<conversation> <head>'): that session's merge of that head soon after confirms.
    """
    ALTER TABLE review_prs ADD COLUMN sandbox_warned_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN sandbox_warned_for TEXT;
    """,
    # When the newest cut turn serve's sweep told of failed, or safety stop was told: one notice each, across restarts.
    """
    ALTER TABLE conversations ADD COLUMN cut_told_at INTEGER;
    """,
    # Sent --now: it wakes its idle recipient at once instead of waiting for a batch.
    """
    ALTER TABLE messages ADD COLUMN goes_now INTEGER NOT NULL DEFAULT 0;
    """,
    # A colleague's approval is one more wait: SQLite changes a column's CHECK only by replacing the column.
    """
    ALTER TABLE asks ADD COLUMN wait_on_kind TEXT
        CHECK (wait_on_kind IN ('owner', 'approval', 'release', 'verifier', 'colleague'));
    UPDATE asks SET wait_on_kind = wait_on;
    ALTER TABLE asks DROP COLUMN wait_on;
    ALTER TABLE asks RENAME COLUMN wait_on_kind TO wait_on;
    """,
    # When a prompt or reply last named a ref; a branch's ref is recorded at every prompt and says nothing of a turn.
    """
    ALTER TABLE refs ADD COLUMN spoken_at INTEGER;
    ALTER TABLE refs ADD COLUMN spoken_turn INTEGER;
    """,
    # When the assistant was told that a turn-cut resume did not go in, by the cut sweep or the undelivered alert:
    # each reads it, so one cut is told of once whichever path tells first.
    "ALTER TABLE messages ADD COLUMN resume_told_at INTEGER;",
    # A production command a card asks the owner to approve: its first option lets that exact text run once, soon.
    """
    ALTER TABLE user_items ADD COLUMN command TEXT;
    ALTER TABLE user_items ADD COLUMN command_run_at INTEGER;
    """,
    # The session that asked for a card's command, which a lead or the assistant may have carded from its draft: only
    # it may run the command once approved.
    "ALTER TABLE user_items ADD COLUMN command_conversation TEXT;",
    # What a sender said is down when it sent --now: an agent's --now needs it.
    """
    ALTER TABLE messages ADD COLUMN prod_alarm TEXT;
    """,
    # Spaces out putting Right Hand's tab name back, as leads.tab_renamed_at does for a lead's.
    "ALTER TABLE surfaces ADD COLUMN tab_renamed_at INTEGER;",
    # Text an agent or bridge typed into a conversation's tab, which its transcript keeps as typed by a person: the
    # stats page leaves out the prompts that match. A hash, not the text.
    """
    CREATE TABLE agent_typing (
        id INTEGER PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        typed_at INTEGER NOT NULL
    );
    CREATE INDEX agent_typing_match ON agent_typing (conversation_id, text_hash, typed_at);
    """,
    # The few typing claims among all recipients: each hook and serve's maintenance pass, inside its write lock, looked
    # for them by reading every row.
    """
    CREATE INDEX message_recipients_typing ON message_recipients (conversation_id)
        WHERE typing_started_at IS NOT NULL;
    """,
    # Who of the colleagues has an open request for changes, as the review poll last read it: a dismissal clears it.
    """
    ALTER TABLE review_prs ADD COLUMN changes_requested_by TEXT NOT NULL DEFAULT '[]';
    """,
    """
    ALTER TABLE review_prs ADD COLUMN sandbox_alive INTEGER;
    ALTER TABLE review_prs ADD COLUMN sandbox_checked_at INTEGER;
    """,
    # When a page or review doc was first registered: what "Created" shows. Rows from before have only their last time.
    """
    ALTER TABLE pages ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0;
    UPDATE pages SET created_at = updated_at;
    ALTER TABLE review_prs ADD COLUMN doc_first_at INTEGER;
    UPDATE review_prs SET doc_first_at = doc_at WHERE doc_at IS NOT NULL;
    """,
    # The times filled in above are not creation times: 0 marks them, and they show as "Created before".
    """
    ALTER TABLE pages ADD COLUMN created_known INTEGER NOT NULL DEFAULT 1;
    UPDATE pages SET created_known = 0;
    ALTER TABLE review_prs ADD COLUMN doc_first_known INTEGER NOT NULL DEFAULT 1;
    UPDATE review_prs SET doc_first_known = 0 WHERE doc_at IS NOT NULL;
    """,
    # The messages thread an Answers card shows under it: the owner's question and the replies to it.
    """
    ALTER TABLE user_items ADD COLUMN thread_id INTEGER;
    CREATE INDEX user_items_thread ON user_items (thread_id) WHERE thread_id IS NOT NULL;
    """,
    """
    ALTER TABLE pins ADD COLUMN starred_at INTEGER;
    ALTER TABLE pages ADD COLUMN starred_at INTEGER;
    """,
    # A done or insight post that corrects an earlier answer names it; an fyi one folds into the Answers' status row.
    """
    ALTER TABLE user_items ADD COLUMN corrects_id INTEGER;
    ALTER TABLE user_items ADD COLUMN fyi INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX user_items_corrects ON user_items (corrects_id) WHERE corrects_id IS NOT NULL;
    """,
    """
    ALTER TABLE review_prs ADD COLUMN force_approved_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN force_approved_by TEXT;
    ALTER TABLE review_prs ADD COLUMN force_approved_oid TEXT;
    ALTER TABLE review_prs ADD COLUMN force_approved_words TEXT;
    ALTER TABLE review_prs ADD COLUMN force_approved_url TEXT;
    """,
    "ALTER TABLE leads ADD COLUMN tool_calls_since_worker INTEGER NOT NULL DEFAULT 0;",
    # Question cards with no post behind them that the owner dismissed; the key names the one notice.
    """
    CREATE TABLE dismissed_needs (
        key TEXT PRIMARY KEY,
        dismissed_at INTEGER NOT NULL
    );
    """,
    # One plain sentence of what an ask is about, for the owner's list; the owner's words stay as recorded.
    "ALTER TABLE asks ADD COLUMN summary TEXT;",
    # Why the assistant ended a turn with a link and posted no result: `bridge post skip`, kept for that turn only.
    """
    CREATE TABLE result_skips (
        id INTEGER PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        at INTEGER NOT NULL,
        reason TEXT NOT NULL
    );
    CREATE INDEX result_skips_conversation ON result_skips (conversation_id, at);
    """,
    """
    ALTER TABLE conversations ADD COLUMN owner_reply_lines INTEGER;
    """,
    # Each /stats line's value per day, as counted; a frozen day is never written again, so a source that later
    # loses its old records cannot change it.
    """
    CREATE TABLE daily_stats (
        day TEXT NOT NULL,
        line_key TEXT NOT NULL,
        value REAL NOT NULL,
        recorded_at INTEGER NOT NULL,
        frozen INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, line_key)
    );
    """,
    """
    CREATE INDEX closed_workers_conversation ON closed_workers (conversation_id);
    """,
    # The owner's review post asked a colleague a question: who was asked, and who answered in the post's thread.
    """
    ALTER TABLE review_slack_posts ADD COLUMN asked_ids TEXT;
    ALTER TABLE review_slack_posts ADD COLUMN answered_at INTEGER;
    ALTER TABLE review_slack_posts ADD COLUMN thread_read_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN slack_question TEXT;
    """,
    # When GitHub says the PR was opened, so a draft's age does not start at the queue's first read of it.
    """
    ALTER TABLE review_prs ADD COLUMN created_at TEXT;
    """,
    # When the running turn that no message of the owner started began; the turn's end clears it.
    """
    ALTER TABLE conversations ADD COLUMN mail_turn_at INTEGER;
    """,
    # A PR a colleague took over: closed_at is set too, so the lanes, notices and merges of the queue pass it by.
    """
    ALTER TABLE review_prs ADD COLUMN handed_over_at INTEGER;
    ALTER TABLE review_prs ADD COLUMN handed_over_by TEXT;
    ALTER TABLE review_prs ADD COLUMN handed_over_to TEXT;
    ALTER TABLE review_prs ADD COLUMN handed_over_decision INTEGER;
    """,
    # Whether the registered doc plays a video, and why it has none; both NULL on a doc registered before this.
    """
    ALTER TABLE review_prs ADD COLUMN doc_has_video INTEGER;
    ALTER TABLE review_prs ADD COLUMN doc_no_video_reason TEXT;
    """,
    # The owner's decision that settled the comment without a draft of its own; one decision may settle many.
    """
    ALTER TABLE colleague_calls ADD COLUMN decision_id INTEGER;
    """,
)

HOOK_BUSY_TIMEOUT_MS = 200
HOOK_RETRY_BUSY_TIMEOUT_MS = 1000
CLI_BUSY_TIMEOUT_MS = 5000
CLI_LOCK_WAIT_MS = 20_000
"""A typed command's wait per write. Right after a wake, writers held the lock 1.5-6 s each, about 10 s back to back,
and SQLite's waiters take no turns: twice that. A command's usual two writes still end within a host worker's 50 s."""
MIGRATE_BUSY_TIMEOUT_MS = 3000
"""Right after a deploy every process migrates at once; a hook waits this long for the first one, within its 5 s."""
SLOW_HOLD_MS = 1000


def connect(path: Path, busy_timeout_ms: int = CLI_BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=busy_timeout_ms / 1000, isolation_level=None)
    # The last connection to close would copy the whole WAL into the database under an exclusive lock, and a hook
    # opening meanwhile waits only its 200 ms; commits' own checkpoints keep the WAL short and block no one.
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # The first read may meet another connection's exclusive lock while it opens or closes the WAL.
    conn.execute(f"PRAGMA busy_timeout = {max(busy_timeout_ms, HOOK_RETRY_BUSY_TIMEOUT_MS)}")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    migrate(conn)
    return conn


def run_typed_command(prog: str, name: str, path: Path, command: Callable[[sqlite3.Connection], int]) -> int:
    """A database still locked after CLI_LOCK_WAIT_MS ends the command with one line, not a traceback."""
    try:
        conn = connect(path, CLI_LOCK_WAIT_MS)
        try:
            return command(conn)
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if not is_lock_error(exc):
            raise
        wait_s = CLI_LOCK_WAIT_MS // 1000
        log_error(f"{prog} {name}", f"the database stayed locked for {wait_s} s: {exc}")
        print(f"{prog}: busy, its database stayed locked for {wait_s} s; try again", file=sys.stderr)
        return 1


def is_lock_error(exc: sqlite3.OperationalError) -> bool:
    # Not by a word in the text: another error's text can name a table such as blocked_notices.
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return str(exc).startswith(("database is locked", "database table is locked"))
    return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def migrate(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version >= len(MIGRATIONS):
        return
    own = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    conn.execute(f"PRAGMA busy_timeout = {max(own, MIGRATE_BUSY_TIMEOUT_MS)}")
    try:
        _ensure_wal(conn)
        with transaction(conn):
            # Another process may have migrated while this one waited for the lock.
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            for script in MIGRATIONS[version:]:
                for statement in _split_statements(script):
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")
    finally:
        conn.execute(f"PRAGMA busy_timeout = {own}")


def _ensure_wal(conn: sqlite3.Connection) -> None:
    """Switching a new database to WAL fails at once, busy wait or not, while another connection holds a lock."""
    deadline = time.monotonic() + MIGRATE_BUSY_TIMEOUT_MS / 1000
    while str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


@contextmanager
def transaction(conn: sqlite3.Connection, retry_busy_timeout_ms: int = 0) -> Generator[sqlite3.Connection]:
    """A write transaction; with retry_busy_timeout_ms, a lock still held after the connection's own wait gets one
    more wait that long. A lock held past SLOW_HOLD_MS goes to slow.log with its caller, as every other writer waits on
    it; a writer that fails on it logs its own error."""
    asked_at = time.monotonic()
    retried = _begin_immediate(conn, retry_busy_timeout_ms)
    held_from = time.monotonic()
    ending_at = held_from
    try:
        yield conn
    except BaseException:
        ending_at = time.monotonic()
        conn.execute("ROLLBACK")
        raise
    else:
        ending_at = time.monotonic()
        conn.execute("COMMIT")
    finally:
        held_ms = (ending_at - held_from) * 1000
        # COMMIT also runs any WAL auto-checkpoint, after the lock is let go; it is shown apart from the hold.
        ending_ms = (time.monotonic() - ending_at) * 1000
        if retried or held_ms >= SLOW_HOLD_MS or ending_ms >= SLOW_HOLD_MS:
            waited_ms = (held_from - asked_at) * 1000
            log_slow(
                "db lock" + (" retried" if retried else ""),
                f"waited {waited_ms:.0f} ms, held {held_ms:.0f} ms, commit {ending_ms:.0f} ms, at {_find_caller()}",
            )


def _begin_immediate(conn: sqlite3.Connection, retry_busy_timeout_ms: int) -> bool:
    # IMMEDIATE takes the write lock up front so concurrent hooks queue on busy_timeout instead of
    # failing mid-transaction with SQLITE_BUSY on lock upgrade.
    try:
        conn.execute("BEGIN IMMEDIATE")
        return False
    except sqlite3.OperationalError as exc:
        if not retry_busy_timeout_ms or "locked" not in str(exc):
            raise
    own = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    conn.execute(f"PRAGMA busy_timeout = {int(retry_busy_timeout_ms)}")
    try:
        conn.execute("BEGIN IMMEDIATE")
    finally:
        conn.execute(f"PRAGMA busy_timeout = {own}")
    return True


def _find_caller() -> str:
    for frame in reversed(traceback.extract_stack()[:-2]):
        if not frame.filename.endswith(("/db.py", "/contextlib.py")):
            return f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno} {frame.name}"
    return "unknown"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def map_ms_to_local_time(at_ms: int, shape: str = "%m-%d %H:%M") -> str:
    """A clock time read next to UTC logs is misread without its zone, so the zone name always follows."""
    return time.strftime(f"{shape} %Z", time.localtime(at_ms / 1000))


def _split_statements(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]
