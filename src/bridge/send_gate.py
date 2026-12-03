"""The Slack sender's PreToolUse hook: lets one send through, and only with the channel and text bridge approved.

The sender runs claude -p in dontAsk mode with the send tool not pre-allowed, so the call goes out only when this hook
answers "allow": a hook that cannot start or that fails sends nothing."""

import hashlib
import json
import os
import sys
from typing import Any, cast

APPROVED_ENV = "BRIDGE_SEND_APPROVED"
ONCE_ENV = "BRIDGE_SEND_ONCE"
SEND_INPUT_KEYS = ("channel_id", "message")


def map_send_to_digest(channel_id: str, message: str) -> str:
    return hashlib.sha256(json.dumps([channel_id, message], ensure_ascii=False).encode()).hexdigest()


def decide_send(tool_input: object, approved: str, once_path: str) -> tuple[str, str]:
    """("allow" | "deny", why). The once file is taken only by a matching call, so a refused one leaves it free."""
    if not isinstance(tool_input, dict) or set(cast(dict[str, Any], tool_input)) != set(SEND_INPUT_KEYS):
        return "deny", "only channel_id and message, as given, may be sent"
    sent = cast(dict[str, Any], tool_input)
    channel_id, message = sent["channel_id"], sent["message"]
    if not isinstance(channel_id, str) or not isinstance(message, str):
        return "deny", "only channel_id and message, as given, may be sent"
    if map_send_to_digest(channel_id, message) != approved:
        return "deny", "not the channel and text that were approved"
    try:
        os.close(os.open(once_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return "deny", "this message was already sent once"
    return "allow", "the approved channel and text"


def main() -> None:
    try:
        call: Any = json.load(sys.stdin)
        tool_input = cast(dict[str, Any], call).get("tool_input") if isinstance(call, dict) else None
        decision, reason = decide_send(tool_input, os.environ[APPROVED_ENV], os.environ[ONCE_ENV])
    # Any failure denies: an error that fell through would leave claude to its own permission rules.
    except Exception as error:
        decision, reason = "deny", f"the send gate failed: {type(error).__name__}"
    output = {"hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason}
    print(json.dumps({"hookSpecificOutput": output}))


if __name__ == "__main__":
    main()
