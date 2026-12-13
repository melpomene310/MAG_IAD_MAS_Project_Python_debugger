"""Bound model calls and execute approved tools for one role."""

from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from typing import Any

from debugmas.config import load_prompt, render
from debugmas.contracts.repository import AgentResponse, PatchSnapshot, RepoWorkspace
from debugmas.experiment.repo_trace import submitted
from debugmas.experiment.tracing import TaskTracer
from debugmas.llm.client import ChatModel, LLMError
from debugmas.runtime.budget import Budget
from debugmas.tools.repository import invoke, schemas

_EDIT = {"replace_text", "apply_patch"}
_INSPECT = {"search", "list_files", "read_file", "get_diff", "run_reproducer", "run_public_tests"}


def _trim_history(messages: list[dict[str, Any]], keep: int) -> None:
    older_tools = [m for m in messages if m["role"] == "tool"][:-keep]
    for message in older_tools:
        content = message["content"]
        if len(content) > 400:
            message["content"] = content[:400] + "\n[Earlier tool output shortened.]"


class Runtime:
    def __init__(
        self,
        model: ChatModel,
        budget: Budget,
        tracer: TaskTracer,
        *,
        max_output: int = 16384,
        keep_tool_results: int = 6,
        local_model: bool = False,
    ) -> None:
        self.model = model
        self.budget = budget
        self.tracer = tracer
        self.max_output = max_output
        self.local_model = local_model
        self.keep_tool_results = max(1, keep_tool_results)

    def run(
        self,
        *,
        role: str,
        prompt: str,
        instruction: str,
        workspace: RepoWorkspace,
        tools: tuple[str, ...],
        max_calls: int,
        token_limit: int | None = None,
        time_limit_s: float | None = None,
        history: list[dict[str, Any]] | None = None,
        edit_window: int = 0,
    ) -> AgentResponse:
        with self.budget.time_box(time_limit_s):
            return self._run(
                role=role,
                prompt=prompt,
                instruction=instruction,
                workspace=workspace,
                tools=tools,
                max_calls=max_calls,
                token_limit=token_limit,
                history=history,
                edit_window=edit_window,
            )

    def _run(
        self,
        *,
        role: str,
        prompt: str,
        instruction: str,
        workspace: RepoWorkspace,
        tools: tuple[str, ...],
        max_calls: int,
        token_limit: int | None = None,
        history: list[dict[str, Any]] | None = None,
        edit_window: int = 0,
    ) -> AgentResponse:
        messages = [{"role": "system", "content": prompt}]
        if history:
            messages.extend(m for m in deepcopy(history) if m["role"] != "system")
        start_usage, start_tokens = self.budget.usage, self.budget.tokens_spent

        def remaining(role_calls: int) -> dict[str, int]:
            tokens = self.budget.remaining_tokens
            if token_limit is not None:
                tokens = min(
                    tokens, max(0, token_limit - (self.budget.tokens_spent - start_tokens))
                )
            return {
                "episode_calls": self.budget.remaining_calls,
                "role_calls": min(role_calls, self.budget.remaining_calls),
                "available_tokens": tokens,
                "seconds": int(self.budget.remaining_time_s),
            }

        intro = render(load_prompt("repo_budget.md"), budget=json.dumps(remaining(max_calls)))
        messages.append({"role": "user", "content": f"{instruction}\n\n{intro.strip()}"})
        content, status = "", "call_limit"
        submissions: list[PatchSnapshot] = []
        checkpoint: PatchSnapshot | None = None
        checks: Counter[tuple[str, str, str]] = Counter()
        idle = 0
        can_edit = bool(_EDIT.intersection(tools))
        edited = False
        for index in range(max_calls):
            available = tools
            if can_edit and not edited and max_calls - index <= edit_window < max_calls:
                available = tuple(
                    t for t in tools if t in _EDIT or t in {"read_file", "get_diff", "submit"}
                )
                if max_calls - index == edit_window:
                    messages.append(
                        {"role": "user", "content": load_prompt("repo_mas_edit_window.md").strip()}
                    )
                    self.tracer.emit("edit_window", agent=role, result={"remaining": edit_window})
            tool_schemas = schemas(available)
            _trim_history(messages, self.keep_tool_results)
            # Bytes plus message overhead are a conservative proxy until provider usage is known.
            estimated_input = len(
                json.dumps([messages, tool_schemas], ensure_ascii=False).encode()
            ) + 16 * len(messages)
            role_remaining = (
                None
                if token_limit is None
                else token_limit - (self.budget.tokens_spent - start_tokens)
            )
            output_limit = self.budget.allocate(
                estimated_input=estimated_input,
                max_output=self.max_output,
                role_remaining=role_remaining,
            )
            if not output_limit:
                status = "timeout" if self.budget.remaining_time_s <= 0 else "budget_limit"
                break
            step = self.budget.calls
            self.tracer.emit("role_call", agent=role, step=step, output_limit=output_limit)
            try:
                bounded = getattr(self.model, "chat_bounded", None)
                response = (
                    bounded(messages, tool_schemas, output_limit, self.budget.remaining_time_s)
                    if bounded is not None
                    else self.model.chat(messages, tool_schemas)
                )
            except LLMError as exc:
                self.budget.record(exc.usage, estimated_input + output_limit)
                self.tracer.emit("llm_error", agent=role, step=step, usage=exc.usage.short())
                status = "llm_error"
                break
            provider_cost = (response.raw_usage or {}).get("cost")
            self.budget.record(
                response.usage, estimated_input + output_limit, provider_cost=provider_cost
            )
            messages.append(response.assistant_message())
            content = response.content or ""
            self.tracer.emit(
                "llm_call",
                agent=role,
                step=step,
                usage=response.usage.short(),
                provider_cost_usd=provider_cost,
                result={
                    "content": content,
                    "finish_reason": response.finish_reason,
                    "tool_calls": [
                        {"id": call.id, "name": call.name} for call in response.tool_calls
                    ],
                },
            )
            if not response.tool_calls:
                status = "complete"
                break
            remind = False
            for call in response.tool_calls:
                if call.name not in available:
                    result = {"ok": False, "status": "invalid", "output": "Tool is unavailable."}
                elif self.budget.remaining_time_s <= 0:
                    result = {"ok": False, "status": "timeout", "output": "Episode deadline."}
                else:
                    try:
                        args = json.loads(call.arguments)
                    except (TypeError, ValueError):
                        args = None
                    result, patch = invoke(workspace, call.name, args, local_model=self.local_model)
                    if call.name in _EDIT and result["ok"]:
                        edited = True
                        checks.clear()
                        idle = 0
                        remind = False
                        if "submit" in tools and not submissions:
                            # Capture the diff before the workspace deadline.
                            saved_result, snapshot = invoke(workspace, "submit", {})
                            if snapshot is not None:
                                checkpoint = replace(snapshot, author=role, step=step)
                            elif saved_result["status"] != "timeout":
                                checkpoint = None  # The edit may have reverted all changes.
                    elif call.name in _INSPECT:
                        idle += 1
                        key = (call.name, result["status"], result["output"])
                        checks[key] += 1
                        if checks[key] % 3 == 0 or (can_edit and idle % 6 == 0):
                            result["feedback"] = load_prompt("repo_repeated_check.md").strip()
                            remind = True
                    if patch is not None:
                        remind = False
                        saved = replace(patch, author=role, step=step)
                        submissions.append(saved)
                        submitted(self.tracer, saved)
                result["remaining"] = remaining(max_calls - index - 1)
                self.tracer.emit("tool_call", agent=role, step=step, tool=call.name, result=result)
                messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)}
                )
            # Keep guidance separate from untrusted tool output. Complete the entire
            # tool-call batch first so every call has a matching reply.
            if remind and index + 1 < max_calls and not self.budget.exhausted():
                messages.append(
                    {"role": "user", "content": load_prompt("repo_repeated_check.md").strip()}
                )
        recovered = None
        if not submissions and checkpoint and status in {"budget_limit", "call_limit", "timeout"}:
            recovered = checkpoint.snapshot_id
            submissions.append(checkpoint)
            self.tracer.emit(
                "patch_recovered",
                agent=role,
                step=checkpoint.step,
                result={"snapshot_id": checkpoint.snapshot_id, "reason": status},
            )
            submitted(self.tracer, checkpoint)
        return AgentResponse(
            content,
            messages,
            self.budget.usage - start_usage,
            status,
            tuple(submissions),
            recovered,
        )
