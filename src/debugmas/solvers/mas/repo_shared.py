"""Public evidence and response parsing shared by the repository MAS solvers."""

from __future__ import annotations

import json
from typing import Any

from debugmas.contracts.repository import AgentResponse
from debugmas.tools.repository import REPO_TOOLS

READ = ("list_files", "search", "read_file", "get_diff")
CHECK = READ + ("run_public_tests", "run_reproducer")
EDIT = REPO_TOOLS
TEST_TOOLS = {"run_public_tests", "run_reproducer"}


def response_object(content: str) -> dict[str, Any]:
    value = content.strip()
    if value.startswith("```") and value.endswith("```"):
        value = value.partition("\n")[2].rsplit("```", 1)[0].strip()
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def public_checks(
    response: AgentResponse, *, history_size: int = 0, snapshot_id: str | None = None
) -> list[dict[str, Any]]:
    names = {}
    checks = []
    snapshot_checks: list[dict[str, Any]] = []
    for message in response.history[history_size:]:
        if message["role"] == "assistant":
            for call in message.get("tool_calls") or ():
                names[call["id"]] = call["function"]["name"]
        if message["role"] == "tool":
            name = names.get(message.get("tool_call_id"))
            result = response_object(message["content"])
            if name in {"replace_text", "apply_patch"} and result.get("ok"):
                checks = []
            if (
                name == "submit"
                and snapshot_id is not None
                and result.get("snapshot_id") == snapshot_id
            ):
                # Keep checks for this exact revision, including checks run after submission.
                snapshot_checks = checks
            if name in TEST_TOOLS:
                checks.append(
                    {
                        "tool": name,
                        "status": result.get("status"),
                        "output": str(result.get("output", ""))[:900],
                    }
                )
    return snapshot_checks if snapshot_id is not None else checks
