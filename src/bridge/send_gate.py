"""The Slack sender's PreToolUse hook: lets one call through, and only the tool and input bridge approved.

The sender runs claude -p in dontAsk mode with no tool pre-allowed, so a call goes out only when this hook answers
"allow": a hook that cannot start or that fails sends nothing."""

import hashlib
import json
import os
import sys
from typing import Any, cast

APPROVED_ENV = "BRIDGE_SEND_APPROVED"
ONCE_ENV = "BRIDGE_SEND_ONCE"


def map_call_to_digest(tool: str, tool_input: object) -> str:
    """One digest for one tool and its exact input: a key more, less or changed is another call."""
    return hashlib.sha256(json.dumps([tool, tool_input], ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def decide_call(tool: object, tool_input: object, approved: str, once_path: str) -> tuple[str, str]:
    """("allow" | "deny", why). The once file is taken only by a matching call, so a refused one leaves it free."""
    if not isinstance(tool, str) or map_call_to_digest(tool, tool_input) != approved:
        return "deny", "not the call that was approved"
    try:
        os.close(os.open(once_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return "deny", "this call was already made once"
    return "allow", "the approved call"


def main() -> None:
    try:
        call: Any = json.load(sys.stdin)
        hook = cast(dict[str, Any], call) if isinstance(call, dict) else {}
        decision, reason = decide_call(
            hook.get("tool_name"), hook.get("tool_input"), os.environ[APPROVED_ENV], os.environ[ONCE_ENV]
        )
    # Any failure denies: an error that fell through would leave claude to its own permission rules.
    except Exception as error:
        decision, reason = "deny", f"the send gate failed: {type(error).__name__}"
    output = {"hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason}
    print(json.dumps({"hookSpecificOutput": output}))


if __name__ == "__main__":
    main()
