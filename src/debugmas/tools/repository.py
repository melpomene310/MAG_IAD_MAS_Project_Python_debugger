"""Model-facing schemas for approved repository operations."""

from __future__ import annotations

import subprocess
from dataclasses import asdict
from typing import Any

from debugmas.contracts.repository import PatchSnapshot, RepoWorkspace

_STRING = {"type": "string"}
_LINE = {"type": "integer", "minimum": 1}

_TOOLS: dict[str, tuple[str, dict[str, Any], tuple[str, ...]]] = {
    "list_files": ("List project files under an optional relative path.", {"path": _STRING}, ()),
    "search": (
        "Find a literal string in project files.",
        {"query": _STRING, "path": _STRING},
        ("query",),
    ),
    "read_file": (
        "Read an inclusive line range from a relative path.",
        {"path": _STRING, "start": _LINE, "end": _LINE},
        ("path",),
    ),
    "apply_patch": ("Apply a unified diff to the working copy.", {"diff": _STRING}, ("diff",)),
    "get_diff": ("Show changes from the initial revision.", {}, ()),
    "run_public_tests": (
        "Run the configured public tests, optionally by test target.",
        {"targets": {"type": "array", "items": _STRING}},
        (),
    ),
    "run_reproducer": (
        "Run a temporary Python reproducer in the sandbox.",
        {"code": _STRING},
        ("code",),
    ),
    "submit": ("Save the current nonempty patch as a candidate.", {}, ()),
}

REPO_TOOLS = tuple(_TOOLS)


def schemas(names: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": fields,
                    "required": list(required),
                    "additionalProperties": False,
                },
            },
        }
        for name in names
        for desc, fields, required in [_TOOLS[name]]
    ]


def _valid(value: Any, schema: dict[str, Any]) -> bool:
    match schema["type"]:
        case "string":
            return isinstance(value, str)
        case "integer":
            return type(value) is int and value >= schema["minimum"]
        case "array":
            return isinstance(value, list) and all(_valid(v, schema["items"]) for v in value)
    return False


def invoke(
    workspace: RepoWorkspace, name: str, args: Any
) -> tuple[dict[str, Any], PatchSnapshot | None]:
    _, fields, required = _TOOLS[name]
    if not isinstance(args, dict):
        return {"ok": False, "status": "invalid", "output": "Invalid tool arguments."}, None
    # A null optional argument has the same meaning as omitting it.
    args = {
        key: value
        for key, value in args.items()
        if value is not None or key in required or key not in fields
    }
    if not set(required).issubset(args):
        missing = ", ".join(sorted(set(required) - args.keys()))
        return {"ok": False, "status": "invalid", "output": f"Missing arguments: {missing}."}, None
    invalid = [
        key for key, value in args.items() if key not in fields or not _valid(value, fields[key])
    ]
    if invalid:
        output = "Unsupported or invalid arguments: " + ", ".join(sorted(invalid))[:200] + "."
        return {"ok": False, "status": "invalid", "output": output}, None
    try:
        result = getattr(workspace, name)(**args)
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "timeout", "output": "Tool timed out."}, None
    except ValueError as exc:
        return {"ok": False, "status": "invalid", "output": str(exc)}, None
    if isinstance(result, PatchSnapshot):
        return {"ok": True, "status": "ok", "snapshot_id": result.snapshot_id}, result
    return asdict(result), None
