"""Bound model calls and execute approved tools for one role."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from typing import Any

from debugmas.contracts.repository import AgentResponse, PatchSnapshot, RepoWorkspace
from debugmas.experiment.repo_trace import submitted
from debugmas.experiment.tracing import TaskTracer
from debugmas.llm.client import ChatModel, LLMError
from debugmas.runtime.budget import Budget
from debugmas.tools.repository import invoke, schemas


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
    ) -> None:
        self.model = model
        self.budget = budget
        self.tracer = tracer
        self.max_output = max_output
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
    ) -> AgentResponse:
        messages = [{"role": "system", "content": prompt}]
        if history:
            messages.extend(m for m in deepcopy(history) if m["role"] != "system")
        messages.append({"role": "user", "content": instruction})
        tool_schemas = schemas(tools)
        start_usage, start_tokens = self.budget.usage, self.budget.tokens_spent
        content, status = "", "call_limit"
        submissions: list[PatchSnapshot] = []
        for _ in range(max_calls):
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
            self.budget.record(response.usage, estimated_input + output_limit)
            messages.append(response.assistant_message())
            content = response.content or ""
            self.tracer.emit(
                "llm_call",
                agent=role,
                step=step,
                usage=response.usage.short(),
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
            for call in response.tool_calls:
                if call.name not in tools:
                    result = {"ok": False, "status": "invalid", "output": "Tool is unavailable."}
                elif self.budget.remaining_time_s <= 0:
                    result = {"ok": False, "status": "timeout", "output": "Episode deadline."}
                else:
                    try:
                        args = json.loads(call.arguments)
                    except (TypeError, ValueError):
                        args = None
                    result, patch = invoke(workspace, call.name, args)
                    if patch is not None:
                        saved = replace(patch, author=role, step=step)
                        submissions.append(saved)
                        submitted(self.tracer, saved)
                self.tracer.emit("tool_call", agent=role, step=step, tool=call.name, result=result)
                messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)}
                )
        return AgentResponse(
            content, messages, self.budget.usage - start_usage, status, tuple(submissions)
        )
