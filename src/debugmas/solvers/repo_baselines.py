"""Baseline architectures for repairing Python repositories."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any

from debugmas.config import ExperimentConfig, load_prompt, render
from debugmas.contracts.repository import (
    PatchSnapshot,
    RepoResult,
    RepoRunContext,
    RepoTask,
    RepoWorkspace,
    ToolResult,
)
from debugmas.experiment.repo_trace import submitted
from debugmas.solvers.repository import (
    initial_instruction,
    register_repo_solver,
    repository_prompt,
    solver_result,
)
from debugmas.tools.repository import REPO_TOOLS


@register_repo_solver("repo_example")
class ExampleSolver:
    def __init__(self, _cfg: ExperimentConfig) -> None:
        pass

    def solve(self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext) -> RepoResult:
        started = time.monotonic()
        response = ctx.runtime.run(
            role="example",
            prompt=repository_prompt("repo_single.md"),
            instruction=initial_instruction(task),
            workspace=workspace,
            tools=REPO_TOOLS,
            max_calls=5,
        )
        result = solver_result(task, ctx, list(response.submissions), started, response.status)
        result.usage = response.usage
        return result


@register_repo_solver("single_agent")
class SingleAgent:
    def __init__(self, cfg: ExperimentConfig) -> None:
        self.cfg = cfg

    def solve(self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext) -> RepoResult:
        started = time.monotonic()
        response = ctx.runtime.run(
            role="single_agent",
            prompt=repository_prompt("repo_single.md"),
            instruction=initial_instruction(task),
            workspace=workspace,
            tools=REPO_TOOLS,
            max_calls=self.cfg.max_steps,
        )
        result = solver_result(task, ctx, list(response.submissions), started, response.status)
        result.usage = response.usage
        return result


def _excerpt(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n[Output truncated.]"


def _checks(result: ToolResult) -> str:
    return f"{result.status}\n{_excerpt(result.output, 1600)}"


def _tool_outputs(history: list[dict[str, Any]], status: str) -> list[str]:
    outputs = []
    for message in history:
        if message["role"] != "tool":
            continue
        try:
            observation = json.loads(message["content"])
        except (TypeError, ValueError):
            continue
        if not isinstance(observation, dict) or observation.get("status") != status:
            continue
        output = observation.get("output")
        if isinstance(output, str) and output.strip():
            outputs.append(output)
    return outputs


@register_repo_solver("workflow")
class Workflow:
    def __init__(self, cfg: ExperimentConfig) -> None:
        self.cfg = cfg

    def solve(self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext) -> RepoResult:
        started = time.monotonic()
        baseline = _checks(workspace.run_public_tests())
        initial = initial_instruction(task)
        candidates: list[PatchSnapshot] = []

        def stage(
            name: str,
            instruction: str,
            tools: tuple[str, ...],
            max_calls: int,
            *,
            history: list[dict[str, Any]] | None = None,
        ):
            return ctx.runtime.run(
                role=f"workflow_{name}",
                prompt=repository_prompt(f"repo_workflow_{name}.md"),
                instruction=instruction,
                workspace=workspace,
                tools=tools,
                max_calls=max_calls,
                history=history,
            )

        location = stage("locate", initial, ("list_files", "search", "read_file"), 4)
        usage = location.usage
        finding = location.content.strip()
        status = location.status
        if status == "call_limit" and not ctx.budget.exhausted():
            summary = stage(
                "locate",
                load_prompt("repo_workflow_locate_finalize.md"),
                (),
                1,
                history=location.history,
            )
            usage += summary.usage
            status = summary.status
            finding = summary.content.strip() or finding
        if not finding:
            observations = _tool_outputs(location.history, "ok")[-2:]
            finding = "\n\n".join(_excerpt(item, 600) for item in observations)

        feedback = last_review = ""
        for _ in range(self.cfg.max_attempts):
            if status in {"llm_error", "timeout", "budget_limit"} or ctx.budget.exhausted():
                break
            repair_input = render(
                load_prompt("repo_workflow_input.md"),
                task=initial,
                finding=finding,
                baseline=baseline,
                feedback=feedback,
            )
            repair = stage(
                "repair",
                repair_input,
                ("read_file", "replace_text", "apply_patch", "get_diff", "run_reproducer"),
                5,
            )
            usage += repair.usage
            status = repair.status
            try:
                patch = replace(workspace.submit(), author="workflow_repair")
                if candidates and candidates[-1].snapshot_id == patch.snapshot_id:
                    raise ValueError("The candidate did not change.")
            except ValueError as exc:
                errors = _tool_outputs(repair.history, "invalid")[-2:]
                failed_edit = render(
                    load_prompt("repo_workflow_failed_edit.md"),
                    reason=_excerpt("\n".join(errors), 800) if errors else str(exc),
                )
                feedback = "\n\n".join(part for part in (last_review, failed_edit) if part)
                continue
            candidates.append(patch)
            submitted(ctx.tracer, patch)
            if ctx.budget.exhausted():
                status = "budget_limit"
                break
            tested = workspace.run_public_tests()
            checks = _checks(tested)
            review_input = render(
                load_prompt("repo_workflow_review_input.md"),
                task=initial,
                diff=_excerpt(patch.diff, 4000),
                baseline=baseline,
                checks=checks,
            )
            review = stage("review", review_input, ("get_diff", "read_file", "run_reproducer"), 3)
            usage += review.usage
            status = review.status
            feedback = last_review = f"{checks}\n\n{_excerpt(review.content, 900)}"
            verdict_line = review.content.strip().partition("\n")[0]
            verdict = (verdict_line.split(maxsplit=1) or [""])[0].removesuffix(":")
            if review.status == "complete":
                if verdict == "ACCEPT" and tested.status in {"ok", "no_tests"}:
                    break
                if verdict == "UNVERIFIED" and tested.status != "tests_failed":
                    status = "review_unverified"
                    break
        result = solver_result(task, ctx, candidates, started, status)
        result.usage = usage
        return result
