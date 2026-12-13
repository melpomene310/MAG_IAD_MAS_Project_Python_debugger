"""Public evidence, bounded role reports and response parsing for repository MAS."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from debugmas.config import load_prompt
from debugmas.contracts.repository import AgentResponse, RepoRunContext, RepoWorkspace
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


def run_report(
    ctx: RepoRunContext,
    *,
    role: str,
    prompt: str,
    instruction: str,
    workspace: RepoWorkspace,
    tools: tuple[str, ...],
    max_calls: int,
    decision: str | None = None,
    token_limit: int | None = None,
    time_limit_s: float | None = None,
    history: list[dict[str, Any]] | None = None,
) -> AgentResponse:
    """Reserve the last call of a read-only role for its report, within all stage caps."""

    def valid(reply: AgentResponse) -> bool:
        item = response_object(reply.content)
        if decision:
            return isinstance(item.get(decision), bool)
        return isinstance(item.get("finding"), str) and bool(item["finding"].strip())

    start = time.monotonic()
    initial_tokens = ctx.budget.remaining_tokens
    work = None
    if max_calls > 1:
        work = ctx.runtime.run(
            role=role,
            prompt=prompt,
            instruction=instruction,
            workspace=workspace,
            tools=tools,
            max_calls=max_calls - 1,
            token_limit=token_limit,
            time_limit_s=time_limit_s,
            history=history,
        )
        if work.status == "complete":
            if valid(work):
                return work
            work = replace(work, status="invalid_report")
        if work.status in {"timeout", "llm_error"} or ctx.budget.exhausted():
            return work
        if token_limit is not None:
            token_limit -= initial_tokens - ctx.budget.remaining_tokens
            if token_limit <= 0:
                return work
        if time_limit_s is not None:
            time_limit_s -= time.monotonic() - start
            if time_limit_s <= 0:
                return work
        history = work.history

    final = load_prompt("repo_mas_finalize.md")
    # Keep the full tool results for the board and use short excerpts in the last request.
    compact = [
        {**msg, "content": msg["content"][:1200]} if msg["role"] == "tool" else msg
        for msg in history or []
    ]
    reply = ctx.runtime.run(
        role=role,
        prompt=prompt,
        instruction=final if work else instruction + "\n" + final,
        workspace=workspace,
        tools=(),
        max_calls=min(1, max_calls),
        token_limit=token_limit,
        time_limit_s=time_limit_s,
        history=compact,
    )
    if work:
        reply = replace(
            reply,
            usage=work.usage + reply.usage,
            history=work.history + reply.history[len(work.history) :],
        )
    if reply.status == "complete" and not valid(reply):
        reply = replace(reply, status="invalid_report")
    ctx.tracer.emit("role_report", agent=role, result={"status": reply.status})
    return reply


def _tool_results(
    response: AgentResponse,
    history_size: int = 0,
) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
    functions = {}
    for message in response.history[history_size:]:
        if message["role"] == "assistant":
            for call in message.get("tool_calls") or ():
                functions[call["id"]] = call["function"]
        if message["role"] == "tool":
            function = functions.get(message.get("tool_call_id"))
            result = response_object(message["content"])
            if function and result:
                yield function["name"], response_object(function.get("arguments") or "{}"), result


def read_evidence(response: AgentResponse) -> list[dict[str, str]]:
    """Retain bounded, public read results even if the investigator cannot conclude."""
    records = []
    for name, args, result in _tool_results(response):
        if name not in READ or not result.get("ok") or not result.get("output"):
            continue
        entry = {
            "tool": name,
            "path": str(args.get("path", ""))[:200],
            "query": str(args.get("query", ""))[:120],
            "output": result["output"][:600],
        }
        if entry not in records:
            records.append(entry)
    return records[-2:]


def public_checks(
    response: AgentResponse, *, history_size: int = 0, snapshot_id: str | None = None
) -> list[dict[str, Any]]:
    checks = []
    snapshot_checks: list[dict[str, Any]] = []
    for name, args, result in _tool_results(response, history_size):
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
                    "full_suite": name == "run_public_tests" and not args.get("targets"),
                    "status": result.get("status"),
                    "output": str(result.get("output", ""))[:900],
                }
            )
    if snapshot_id is None or response.recovered_snapshot_id == snapshot_id:
        return checks
    return snapshot_checks


def suite_outcome(checks: list[dict[str, Any]]) -> str | None:
    """Only consistent results from the configured, unfiltered public command count."""
    outcomes = {
        row["status"]
        for row in checks
        if row.get("full_suite") and row["status"] in {"ok", "tests_failed"}
    }
    return outcomes.pop() if len(outcomes) == 1 else None


def record_restore(ctx: RepoRunContext, role: str, rejected: str, selected: str) -> None:
    ctx.tracer.emit(
        "candidate_restored",
        agent=role,
        result={
            "rejected_snapshot_id": rejected,
            "snapshot_id": selected,
            "reason": "public_test_regression",
        },
    )
