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
        "Find one literal string in project files. Use a simple symbol or text fragment.",
        {"query": _STRING, "path": _STRING},
        ("query",),
    ),
    "read_file": (
        "Read a relative file path with optional inclusive, 1-based line bounds.",
        {"path": _STRING, "start": _LINE, "end": _LINE},
        ("path",),
    ),
    "replace_text": (
        "Replace one exact UTF-8 text block from the current file, including its indentation.",
        {"path": _STRING, "old": _STRING, "new": _STRING},
        ("path", "old", "new"),
    ),
    "apply_patch": ("Apply a Git unified diff to the working copy.", {"diff": _STRING}, ("diff",)),
    "get_diff": ("Show changes from the initial revision.", {}, ()),
    "run_public_tests": (
        "Run the configured public tests, optionally by test target.",
        {"targets": {"type": "array", "items": _STRING}},
        (),
    ),
    "run_reproducer": (
        "Run temporary Python against the current working tree. A nonzero exit indicates failure.",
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
    workspace: RepoWorkspace, name: str, args: Any, *, local_model: bool = False
) -> tuple[dict[str, Any], PatchSnapshot | None]:
    _, fields, required = _TOOLS[name]
    error = {"ok": False, "status": "invalid", "output": "Invalid tool arguments."}
    if not isinstance(args, dict):
        return error, None
    # Ollama may fill omitted optional fields with null. Keep the frozen API strict.
    if local_model:
        args = {
            key: value
            for key, value in args.items()
            if value is not None or key in required or key not in fields
        }
    missing = sorted(set(required) - args.keys())
    invalid = [
        key for key, value in args.items() if key not in fields or not _valid(value, fields[key])
    ]
    if missing or invalid:
        if local_model:
            label = "Missing arguments" if missing else "Unsupported or invalid arguments"
            error["output"] = f"{label}: {', '.join(missing or sorted(invalid))[:200]}."
        return error, None
    try:
        result = getattr(workspace, name)(**args)
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "timeout", "output": "Tool timed out."}, None
    except ValueError as exc:
        return {"ok": False, "status": "invalid", "output": str(exc)}, None
    if isinstance(result, PatchSnapshot):
        return {"ok": True, "status": "ok", "snapshot_id": result.snapshot_id}, result
    return asdict(result), None
