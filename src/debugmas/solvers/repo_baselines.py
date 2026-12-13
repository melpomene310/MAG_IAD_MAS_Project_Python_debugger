"""Baseline architectures for repairing Python repositories."""

from __future__ import annotations

import json
import time
from dataclasses import replace

from debugmas.config import ExperimentConfig, load_prompt, render
from debugmas.contracts.repository import (
    PatchSnapshot,
    RepoResult,
    RepoRunContext,
    RepoTask,
    RepoWorkspace,
)
from debugmas.experiment.repo_trace import submitted
from debugmas.solvers.repository import initial_instruction, register_repo_solver, solver_result
from debugmas.tools.repository import REPO_TOOLS


@register_repo_solver("repo_example")
class ExampleSolver:
    def __init__(self, _cfg: ExperimentConfig) -> None:
        pass

    def solve(self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext) -> RepoResult:
        started = time.monotonic()
        response = ctx.runtime.run(
            role="example",
            prompt=load_prompt("repo_single.md"),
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
            prompt=load_prompt("repo_single.md"),
            instruction=initial_instruction(task),
            workspace=workspace,
            tools=REPO_TOOLS,
            max_calls=self.cfg.max_steps,
        )
        result = solver_result(task, ctx, list(response.submissions), started, response.status)
        result.usage = response.usage
        return result


@register_repo_solver("workflow")
class Workflow:
    def __init__(self, cfg: ExperimentConfig) -> None:
        self.cfg = cfg

    def solve(self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext) -> RepoResult:
        started = time.monotonic()
        base = workspace.run_public_tests()
        initial = initial_instruction(task)
        candidates: list[PatchSnapshot] = []

        def stage(name: str, instruction: str, tools: tuple[str, ...], max_calls: int):
            return ctx.runtime.run(
                role=f"workflow_{name}",
                prompt=load_prompt(f"repo_workflow_{name}.md"),
                instruction=instruction,
                workspace=workspace,
                tools=tools,
                max_calls=max_calls,
            )

        location = stage("locate", initial, ("list_files", "search", "read_file"), 5)
        usage = location.usage
        checks = f"Baseline checks ({base.status}):\n{base.output}"
        last_check = checks
        status = location.status
        for _ in range(self.cfg.max_attempts):
            if status in {"llm_error", "timeout", "budget_limit"} or ctx.budget.exhausted():
                break
            repair_input = render(
                load_prompt("repo_workflow_input.md"),
                task=initial,
                finding=location.content,
                checks=checks,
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
                feedback = []
                for message in repair.history:
                    if message["role"] != "tool":
                        continue
                    try:
                        observation = json.loads(message["content"])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(observation, dict) and observation.get("status") == "invalid":
                        feedback.append(observation.get("output", ""))
                failed_edit = render(
                    load_prompt("repo_workflow_failed_edit.md"),
                    reason="\n".join(feedback[-2:])[:800] or str(exc),
                )
                checks = f"{last_check}\n{failed_edit}"
                continue
            candidates.append(patch)
            submitted(ctx.tracer, patch)
            if ctx.budget.exhausted():
                status = "budget_limit"
                break
            tested = workspace.run_public_tests()
            checks = f"Public checks ({tested.status}):\n{tested.output}"
            review_input = render(
                load_prompt("repo_workflow_input.md"),
                task=initial,
                finding=location.content,
                checks=checks,
            )
            review = stage("review", review_input, ("get_diff", "read_file", "run_reproducer"), 3)
            usage += review.usage
            status = review.status
            checks += f"\nReview:\n{review.content}"
            last_check = checks
            if (
                tested.status in {"ok", "no_tests"}
                and review.status == "complete"
                and review.content.strip() == "ACCEPT"
            ):
                break
        result = solver_result(task, ctx, candidates, started, status)
        result.usage = usage
        return result
