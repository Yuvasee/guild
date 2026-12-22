import json
import time
from datetime import UTC, datetime
from pathlib import Path

from conftest import BridgeEnv, SpawnProcess, wait_for

from bridge.compaction import (
    CONTINUE_PROMPT,
    ContextReading,
    estimate_pending_tokens,
    map_screen_to_box_lines,
    map_screen_to_draft,
    map_screen_to_idle,
    map_screen_to_transcript,
    map_screen_to_waiting,
    read_transcript_tail,
)


def _assistant(tokens: int, sidechain: bool = False, at: str = "") -> str:
    usage = {"input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": tokens - 20}
    usage["output_tokens"] = 10
    entry = {"type": "assistant", "isSidechain": sidechain, "message": {"role": "assistant", "usage": usage}}
    entry["timestamp"] = at or datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return json.dumps(entry) + "\n"


def _synthetic() -> str:
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    message = {"role": "assistant", "model": "<synthetic>", "usage": usage}
    return json.dumps({"type": "assistant", "message": message, "timestamp": "2026-11-10T08:14:39.000Z"}) + "\n"


def _context(result_stdout: str) -> str:
    if not result_stdout.strip():
        return ""
    return str(json.loads(result_stdout)["hookSpecificOutput"]["additionalContext"])


def test_context_size_comes_from_the_newest_main_thread_usage(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    filler = json.dumps({"type": "user", "message": {"content": "x" * 400_000}}) + "\n"
    at = "2026-11-02T14:16:10.000Z"
    transcript.write_text(_assistant(1_000) + filler + _assistant(5_000, at=at) + _assistant(9_000, sidechain=True))
    tail = read_transcript_tail(transcript)
    assert tail and tail.reading == ContextReading(5_000, 1793628970000)
    assert read_transcript_tail(tmp_path / "missing.jsonl") is None


def test_a_failed_requests_stand_in_message_does_not_reset_the_context_size(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    at = "2026-11-02T14:16:10.000Z"
    transcript.write_text(_assistant(900_000, at=at) + _synthetic() + _synthetic())
    tail = read_transcript_tail(transcript)
    assert tail and tail.reading == ContextReading(900_000, 1793628970000)


def test_warning_then_notes_come_back_after_compaction(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "compact_at_tokens = 500000\n")
    pid = spawn_process()
    bridge_env.write_session_file(pid, "conv-k")
    transcript = bridge_env.root / "t.jsonl"
    transcript.write_text(_assistant(450_000))
    base = {"session_id": "conv-k", "transcript_path": str(transcript)}

    below = bridge_env.hook("UserPromptSubmit", {**base, "prompt": "go", "prompt_id": "p1"}, pid)
    assert "Context reached" not in _context(below.stdout)

    with transcript.open("a") as f:
        f.write(_assistant(510_000))
    # Stop cannot carry context to the model, so the warning waits for the next event that can.
    bridge_env.hook("Stop", {**base, "last_assistant_message": "done"}, pid)
    warned = bridge_env.hook("UserPromptSubmit", {**base, "prompt": "more", "prompt_id": "p2"}, pid)
    assert "Context reached 510k tokens" in _context(warned.stdout)
    again = bridge_env.hook("PostToolUse", {**base, "tool_name": "Bash"}, pid)
    assert "Context reached" not in _context(again.stdout), "one warning per compaction cycle"

    kept = bridge_env.cli("keep", "decided: ship v2 behind a flag; PR acme/web#7", pid=pid)
    assert kept.returncode == 0, kept.stderr

    with transcript.open("a") as f:
        f.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
    restored = bridge_env.hook("SessionStart", {**base, "source": "compact"}, pid)
    assert "decided: ship v2 behind a flag; PR acme/web#7" in _context(restored.stdout)
    quiet = bridge_env.hook("UserPromptSubmit", {**base, "prompt": "after", "prompt_id": "p4"}, pid)
    assert "Context reached" not in _context(quiet.stdout), "usage from before the boundary is not the new size"

    with transcript.open("a") as f:
        f.write(_assistant(520_000))
    rewarned = bridge_env.hook("UserPromptSubmit", {**base, "prompt": "next", "prompt_id": "p5"}, pid)
    assert "Context reached 520k tokens" in _context(rewarned.stdout), "a new cycle warns again"


def test_a_new_list_shows_the_lines_of_the_old_one_it_drops(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    pid = spawn_process()
    bridge_env.write_session_file(pid, "conv-r")
    bridge_env.hook("SessionStart", {"session_id": "conv-r", "source": "startup"}, pid)

    first = bridge_env.cli("keep", "PROJ-34 is mine since 11-03\nPR acme/web#7 waits for review", pid=pid)
    second = bridge_env.cli("keep", "PR acme/web#7 waits for review\nnext: deploy asked", pid=pid)
    third = bridge_env.cli("keep", "PR acme/web#7 waits for review\nnext: deploy asked\nPROJ-34 is mine", pid=pid)

    assert "This replaced" not in first.stdout
    assert "This replaced the list you saved" in second.stdout
    assert second.stdout.rstrip().endswith("PROJ-34 is mine since 11-03")
    assert "PR acme/web#7" not in second.stdout.split("This replaced", 1)[1]
    assert "This replaced" not in third.stdout, "a list that keeps every line of the old one replaces it quietly"


def test_a_large_tool_result_counts_before_the_api_does(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "compact_at_tokens = 500000\n")
    pid = spawn_process()
    bridge_env.write_session_file(pid, "conv-big")
    transcript = bridge_env.root / "big.jsonl"
    transcript.write_text(_assistant(450_000))
    base = {"session_id": "conv-big", "transcript_path": str(transcript)}
    bridge_env.hook("UserPromptSubmit", {**base, "prompt": "go", "prompt_id": "p1"}, pid)
    result = bridge_env.hook("PostToolUse", {**base, "tool_name": "Read", "tool_response": "x" * 300_000}, pid)
    assert "Context reached 525k tokens" in _context(result.stdout)


def test_the_first_hooks_after_compaction_do_not_warn_from_the_old_size(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "compact_at_tokens = 600000\n")
    pid = spawn_process()
    bridge_env.write_session_file(pid, "conv-race")
    transcript = bridge_env.root / "race.jsonl"
    boundary = json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n"
    transcript.write_text(boundary + _assistant(601_000))
    base = {"session_id": "conv-race", "transcript_path": str(transcript)}

    # Compacted by hand before bridge warned, and Claude Code has not written the boundary yet.
    bridge_env.hook("SessionStart", {**base, "source": "compact"}, pid)
    stale = bridge_env.hook("UserPromptSubmit", {**base, "prompt": "<task-notification>x", "prompt_id": "p1"}, pid)
    assert "Context reached" not in _context(stale.stdout)

    with transcript.open("a") as f:
        f.write(boundary + _assistant(84_000))
    bridge_env.hook("PostToolUse", {**base, "tool_name": "Bash"}, pid)
    with transcript.open("a") as f:
        f.write(_assistant(605_000))
    fresh = bridge_env.hook("PostToolUse", {**base, "tool_name": "Bash"}, pid)
    assert "Context reached 605k tokens" in _context(fresh.stdout)


def test_a_subagent_never_takes_the_main_conversations_warning(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "compact_at_tokens = 600000\n")
    pid = spawn_process()
    bridge_env.write_session_file(pid, "conv-sub")
    transcript = bridge_env.root / "sub.jsonl"
    transcript.write_text(_assistant(601_000))
    base = {"session_id": "conv-sub", "transcript_path": str(transcript)}

    sub = bridge_env.hook("PostToolUse", {**base, "tool_name": "Bash", "agent_id": "a0000001"}, pid)
    assert "Context reached" not in _context(sub.stdout)
    main = bridge_env.hook("PostToolUse", {**base, "tool_name": "Bash"}, pid)
    assert "Context reached 601k tokens" in _context(main.stdout)


def test_an_image_counts_as_an_image_not_as_its_base64(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "compact_at_tokens = 600000\n")
    pid = spawn_process()
    bridge_env.write_session_file(pid, "conv-img")
    transcript = bridge_env.root / "img.jsonl"
    transcript.write_text(_assistant(475_000))
    base = {"session_id": "conv-img", "transcript_path": str(transcript)}
    screenshot = {"type": "image", "file": {"base64": "iVBOR" * 105_000, "type": "image/png"}}
    result = bridge_env.hook("PostToolUse", {**base, "tool_name": "Read", "tool_response": screenshot}, pid)
    assert "Context reached" not in _context(result.stdout)
    text = {"media_type": "text/plain", "data": "x" * 520_000}
    result = bridge_env.hook("PostToolUse", {**base, "tool_name": "mcp__x", "tool_response": text}, pid)
    assert "Context reached 605k tokens" in _context(result.stdout), "only image data is discounted"
    listed = estimate_pending_tokens("PostToolUse", {"tool_response": ["a"] * 200_000})
    assert listed >= 200_000, "structure counts as it is serialized"


IDLE = "──────\n\u276f\u00a0\n──────\n  Opus | 61% ctx\n  -- INSERT -- ⏵⏵ auto mode on\n"


TORN = (
    "✻ Cooked for 7s · done 11:50\n"
    "                                   ✔ Update installed · /restart to apply\n"
    "──────────────────────────────\n"
    "\u276f\u00a0\n"
    "  Opus 5.5 | 65% ctx | ~/acme-co\n"
    "  -- INSERT --8⏵⏵ bypass permissi/monorepoabshell\n"
    "                                        (shift+tab to cycle)\n"
)


def test_a_box_whose_redraw_lost_its_closing_rule_ends_at_the_footer() -> None:
    assert map_screen_to_idle(TORN)
    assert map_screen_to_draft(TORN) == ""
    typed = TORN.replace("\u276f\u00a0", "\u276f [bridge] Peer message #51 from xavi, not\n  from the user")
    assert not map_screen_to_idle(typed)
    assert map_screen_to_draft(typed) == "[bridge] Peer message #51 from xavi, not from the user"
    footer_first = TORN.replace("  Opus 5.5 | 65% ctx | ~/acme-co\n", "").replace("\u276f\u00a0", "\u276f half")
    assert map_screen_to_draft(footer_first) == "half", "the mode line ends it too"


GLYPH_ON_STATUS = (
    "✻ Brewed for 1m 45s · done 11:19\n"
    "\u276f\u00a0\n"
    "──────────────────────────────\n"
    "\u276f\u00a0Opus 5.5 | 56% ctx | 37% wk | ~/acme-co\n"
    "  -- INSERT -- ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
    "             60        40\n"
    "                                        (shift+tab to cycle)\n"
)
"""A frame torn the other way: the box's glyph sits on the status line, and the box's text is on no row."""


def test_a_box_glyph_drawn_over_the_status_line_is_no_box() -> None:
    probed = GLYPH_ON_STATUS.replace("\u00a0Opus", "\u00a0.pus")

    assert map_screen_to_draft(GLYPH_ON_STATUS) is None
    assert map_screen_to_draft(probed) is None, "a key typed into it shows over the status line"
    assert not map_screen_to_waiting(GLYPH_ON_STATUS)
    assert not map_screen_to_idle(GLYPH_ON_STATUS)
    assert map_screen_to_draft(GLYPH_ON_STATUS.replace("\u276f\u00a0Opus", "  Opus")) is None
    quoting = TORN.replace("\u276f\u00a0", "\u276f [bridge] Peer message #9: why is Opus 5.5 | 8% ctx shown")
    assert map_screen_to_draft(quoting) == "[bridge] Peer message #9: why is Opus 5.5 | 8% ctx shown"
    no_status_row = TORN.replace("  Opus 5.5 | 65% ctx | ~/acme-co\n", "")
    quoting_alone = no_status_row.replace("\u276f\u00a0", "\u276f why is Opus 5.5 | 8% ctx shown")
    assert map_screen_to_draft(quoting_alone) == "why is Opus 5.5 | 8% ctx shown", "no empty box row over its rule"
    typed = GLYPH_ON_STATUS.replace("\u00a0Opus 5.5", "\u00a0/compact")
    assert map_screen_to_draft(typed) is None
    assert "/compact" not in map_screen_to_transcript(typed), "the glyph's line is no submitted prompt"
    marks = GLYPH_ON_STATUS.replace("\u00a0Opus 5.5 | 56% ctx | 37% wk | ~/acme-co", "\u00a0\u23f5\u23f5 on")
    assert map_screen_to_draft(marks) == "\u23f5\u23f5 on", "only the status line under the glyph hides the box"


def test_screen_is_idle_only_with_an_empty_prompt_and_nothing_in_the_way() -> None:
    assert map_screen_to_idle(IDLE)
    assert not map_screen_to_idle(IDLE.replace("\u276f\u00a0", "\u276f half-typed message"))
    assert not map_screen_to_idle("✻ Churning… (esc to interrupt)\n" + IDLE)
    assert not map_screen_to_idle(IDLE.replace("-- INSERT --", "-- NORMAL --"))
    assert not map_screen_to_idle("sam@mac ~ \u276f\u00a0\n"), "a shell prompt is not Claude Code's input box"
    assert not map_screen_to_idle(IDLE.replace("\u276f\u00a0\n", "\u276f\u00a0\n  second line of a draft\n"))
    assert not map_screen_to_idle(IDLE + "\u276f half-typed below an old prompt\n")
    assert not map_screen_to_idle("\u276f No, exit\n  Yes, I trust this folder\n Enter to confirm · Esc to cancel\n")


def test_an_empty_line_in_the_box_is_kept_where_the_draft_drops_it() -> None:
    under_empty = IDLE.replace("\u276f\u00a0\n", "\u276f\u00a0\n  /compact\n")
    two_empty = IDLE.replace("\u276f\u00a0\n", "\u276f\u00a0\n   \n")

    assert map_screen_to_draft(under_empty) == "/compact"
    assert map_screen_to_box_lines(under_empty) == ["", "/compact"]
    assert map_screen_to_draft(two_empty) == ""
    assert map_screen_to_box_lines(two_empty) == ["", ""]
    assert not map_screen_to_idle(two_empty)
    assert map_screen_to_box_lines(IDLE) == [""]
    assert map_screen_to_box_lines(TORN) == [""], "a torn box's blank rows are not its lines"


def test_in_agterm_bridge_types_compact_then_continue(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "compact_at_tokens = 600000\n")
    agterm = {"AGTERM_SESSION_ID": "TAB-9", "AGTERM_PANE_ID": "PANE-9"}
    pid = spawn_process(env=agterm)
    bridge_env.write_session_file(pid, "conv-d")
    transcript = bridge_env.root / "d.jsonl"
    transcript.write_text(_assistant(600_500))
    base = {"session_id": "conv-d", "transcript_path": str(transcript)}

    asked = bridge_env.hook("PostToolUse", {**base, "tool_name": "Bash"}, pid, extra_env=agterm)
    assert "end your turn at once" in _context(asked.stdout)
    bridge_env.hook("Stop", {**base, "last_assistant_message": "saved"}, pid, extra_env=agterm)
    # Its Enter goes alone; read_text turns "\r\n" into "\n".
    _wait_for_log(bridge_env, "PANE-9 /compact\nsession type --target TAB-9 --pane-id PANE-9 \n")

    bridge_env.hook("SessionStart", {**base, "source": "compact"}, pid, extra_env=agterm)
    _wait_for_log(bridge_env, "you saved no notes with `bridge keep` before it. Continue where you left off")
    assert "are above" not in bridge_env.stub_log.read_text()
    deadline = time.monotonic() + 5
    with bridge_env.connect() as conn:
        while conn.execute("SELECT compact_phase FROM conversations").fetchone()[0] and time.monotonic() < deadline:
            time.sleep(0.1)
        assert conn.execute("SELECT compact_phase FROM conversations").fetchone()[0] is None
    # A compaction the user starts by hand is not followed by a typed "continue".
    bridge_env.hook("SessionStart", {**base, "source": "compact"}, pid, extra_env=agterm)
    # Past the two idle looks a wrongly started driver would need before typing.
    time.sleep(6)
    assert bridge_env.stub_log.read_text().count("Continue where you left off") == 1


def test_a_dropped_enter_is_pressed_again(bridge_env: BridgeEnv, spawn_process: SpawnProcess) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "compact_at_tokens = 600000\n")
    agterm = {"AGTERM_SESSION_ID": "TAB-8", "AGTERM_PANE_ID": "PANE-8", "STUB_DROP_ENTER": "1"}
    pid = spawn_process(env=agterm)
    bridge_env.write_session_file(pid, "conv-e")
    transcript = bridge_env.root / "e.jsonl"
    transcript.write_text(_assistant(600_500))
    base = {"session_id": "conv-e", "transcript_path": str(transcript)}
    bridge_env.hook("PostToolUse", {**base, "tool_name": "Bash"}, pid, extra_env=agterm)
    assert bridge_env.cli("keep", "PR acme/web#7 waits for review", pid=pid).returncode == 0
    bridge_env.hook("Stop", {**base, "last_assistant_message": "saved"}, pid, extra_env=agterm)
    _wait_for_log(bridge_env, "PANE-8 /compact\nsession type --target TAB-8 --pane-id PANE-8 \n")

    bridge_env.hook("SessionStart", {**base, "source": "compact"}, pid, extra_env=agterm)
    _wait_for_log(bridge_env, "the notes you saved with `bridge keep` are above. Continue where you left off")
    assert wait_for(lambda: not Path(bridge_env.env["STUB_DRAFT"] + "-PANE-8").exists())
    log = bridge_env.stub_log.read_text()
    assert log.count("Continue where you left off") == 1
    # The lone Enters after it, the first one dropped: read_text turns "\r\n" into "\n".
    assert log.split("Continue where you left off")[1].count("--pane-id PANE-8 \n") == 2


def test_draft_is_the_text_inside_the_input_box() -> None:
    rule = "\u2500" * 20
    assert map_screen_to_draft(f"{rule}\n\u276f\u00a0\n{rule}\n  -- INSERT --") == ""
    assert map_screen_to_draft(f"output\n{rule}\n\u276f {CONTINUE_PROMPT}\n{rule}") == CONTINUE_PROMPT
    assert map_screen_to_draft(f"{rule}\n\u276f first half\n  second half\n{rule}") == "first half second half"
    assert map_screen_to_draft("\u276f a shell prompt") is None


def test_a_box_whose_top_rule_is_all_session_title_is_read() -> None:
    rule = "\u2500" * 60
    title = " [bridge] Compaction is done and the notes are above. Cont\u2026".ljust(58)[:58] + " \u2500"
    above = "\u273b Crunched for 2s \u00b7 done 21:45\n" + " " * 26 + "\u2714 Update installed \u00b7 /restart to apply"
    footer = "  Opus 5.6 | 74% ctx | ~/repo\n  -- INSERT -- \u23f5\u23f5 bypass permissions on (shift+tab to cycle)"
    screen = f"{above}\n{title}\n\u276f\u00a0\n{rule}\n{footer}"
    assert len(title) == len(rule)
    assert map_screen_to_idle(screen) and map_screen_to_draft(screen) == ""
    typed = screen.replace("\u276f\u00a0", "\u276f fix the login")
    assert map_screen_to_draft(typed) == "fix the login" and not map_screen_to_idle(typed)
    assert map_screen_to_draft(f"{title}\n\u276f a prompt\n  its answer") is None, "no rule closes it"


def test_a_clear_hint_left_on_the_box_line_is_no_draft() -> None:
    rule = "\u2500" * 60
    hint = " " * 99 + "new task? /clear to save 108.7k tokens"
    above = " " * 78 + "new task? /clear to save 108.7k tokens \u00b7 Checking for updates"
    screen = f"{above}\n{rule}\n\u276f\u00a0{hint}\n{rule}"
    assert map_screen_to_draft(f"{screen}\n  Opus 5.5 | 10% ctx | ~/repo\n  -- INSERT --") == ""
    typed = screen.replace("\u00a0 ", "\u00a0[bridge] Peer message #89", 1)
    assert map_screen_to_draft(typed) == "[bridge] Peer message #89"


def _wait_for_log(bridge_env: BridgeEnv, needle: str) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if bridge_env.stub_log.exists() and needle in bridge_env.stub_log.read_text():
            return
        time.sleep(0.2)
    raise AssertionError(
        f"{needle!r} never typed; log: {bridge_env.stub_log.read_text() if bridge_env.stub_log.exists() else ''}"
    )


def test_a_driven_compaction_whose_start_cannot_write_is_still_continued(
    bridge_env: BridgeEnv, spawn_process: SpawnProcess
) -> None:
    config = Path(bridge_env.env["BRIDGE_CONFIG"])
    config.write_text(config.read_text() + "compact_at_tokens = 600000\n")
    agterm = {"AGTERM_SESSION_ID": "TAB-7", "AGTERM_PANE_ID": "PANE-7"}
    pid = spawn_process(env=agterm)
    bridge_env.write_session_file(pid, "conv-f")
    transcript = bridge_env.root / "f.jsonl"
    transcript.write_text(_assistant(600_500))
    base = {"session_id": "conv-f", "transcript_path": str(transcript)}
    bridge_env.hook("PostToolUse", {**base, "tool_name": "Bash"}, pid, extra_env=agterm)
    assert bridge_env.cli("keep", "PR acme/web#7 waits for review", pid=pid).returncode == 0
    bridge_env.hook("Stop", {**base, "last_assistant_message": "saved"}, pid, extra_env=agterm)
    _wait_for_log(bridge_env, "PANE-7 /compact\nsession type --target TAB-7 --pane-id PANE-7 \n")

    blocker = bridge_env.connect()
    blocker.execute("BEGIN IMMEDIATE")
    try:
        restored = bridge_env.hook("SessionStart", {**base, "source": "compact"}, pid, extra_env=agterm)
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()

    assert "PR acme/web#7 waits for review" in _context(restored.stdout)
    _wait_for_log(bridge_env, "the notes you saved with `bridge keep` are above. Continue where you left off")
    with bridge_env.connect() as conn:
        assert wait_for(lambda: conn.execute("SELECT compact_phase FROM conversations").fetchone()[0] is None)
    with transcript.open("a") as f:
        f.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
    bridge_env.hook("UserPromptSubmit", {**base, "prompt": CONTINUE_PROMPT, "prompt_id": "c1"}, pid, extra_env=agterm)
    with bridge_env.connect() as conn:
        warned_at, compacted_at = conn.execute("SELECT compact_warned_at, compacted_at FROM conversations").fetchone()
    assert (warned_at, compacted_at is not None) == (None, True), "the next cycle can warn again"


def test_the_slash_command_list_under_the_box_is_not_the_box() -> None:
    """A host worker's Claude Code marks the chosen command with the prompt glyph; /compact was typed, never sent."""
    screen = "\n".join(
        [
            "\u273b Churned for 5m 50s \u00b7 done 13:00",
            "\u2500" * 60,
            "\u276f /compact",
            "\u2500" * 60,
            "  \u276f /compact                           Free up context by summarizing the conversation so far",
            "    /companion                         Start and supervise a runner while the parent does scoped work",
            "                                       and keeps an HTML explanation in the session.",
            "    /autocompact                       Set how full the context gets before auto-summarizing",
        ]
    )
    assert map_screen_to_draft(screen) == "/compact"
    assert not map_screen_to_idle(screen)
