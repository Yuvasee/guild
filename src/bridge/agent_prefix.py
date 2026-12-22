import re
from typing import cast

ROBOT = "🤖"
CLAUDE_PREFIX = f"{ROBOT} Claude:"
TITLE_RULE = (
    f"'{CLAUDE_PREFIX}' goes only at the start of comment and issue description bodies on GitHub and of replies on "
    "Linear (not a PR description, a Linear description or an issue's first comment), never at the start of a PR, "
    "issue or commit title"
)
LINEAR_SAVE_ISSUE_TOOL = "mcp__claude_ai_Linear__save_issue"
LINEAR_CREATE_ISSUE_TOOL = "mcp__claude_ai_Linear__CreateIssue"
LINEAR_ISSUE_TOOLS = (
    LINEAR_SAVE_ISSUE_TOOL,
    LINEAR_CREATE_ISSUE_TOOL,
    "mcp__claude_ai_Linear__UpdateIssue",
    "mcp__claude_ai_Linear__BulkUpdateIssue",
)
LINEAR_WRITE_TOOLS = (
    *LINEAR_ISSUE_TOOLS,
    "mcp__claude_ai_Linear__save_comment",
    "mcp__claude_ai_Linear__PostComment",
    "mcp__claude_ai_Linear__EditComment",
)
ARTIFACT_TOOL = "Artifact"
# Actions that publish nothing; a missing action is a publish, and delete is refused with publishing.
ARTIFACT_READ_ACTIONS = frozenset({"read", "list", "open", "quickstart"})


def is_artifact_publish(payload: dict[str, object]) -> bool:
    if payload.get("tool_name") != ARTIFACT_TOOL:
        return False
    tool_input = payload.get("tool_input")
    action = cast(dict[str, object], tool_input).get("action") if isinstance(tool_input, dict) else None
    return action not in ARTIFACT_READ_ACTIONS


_LEADING_PREFIX_RE = re.compile(rf"^\s*{ROBOT}(?:\s*Claude\s*:)?\s*")


def strip_agent_prefix(title: str) -> str:
    """A title with a leading robot or robot-and-Claude prefix taken off; any other title as it is."""
    stripped = _LEADING_PREFIX_RE.sub("", title, count=1)
    return stripped if stripped else title


def is_prefixed(title: str) -> bool:
    return title.lstrip().startswith(ROBOT)
