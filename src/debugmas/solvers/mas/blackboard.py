"""Coordinate repository specialists through a versioned public blackboard."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from debugmas.config import ExperimentConfig, load_prompt, render
from debugmas.contracts.repository import (
    PatchSnapshot,
    RepoResult,
    RepoRunContext,
    RepoTask,
    RepoWorkspace,
)
from debugmas.llm.usage import Usage
from debugmas.solvers.mas.repo_shared import CHECK, EDIT, READ, public_checks, response_object
from debugmas.solvers.repository import (
    initial_instruction,
    register_repo_solver,
    repository_prompt,
    solver_result,
)

ROLES = {"investigator": READ, "reproducer": CHECK, "developer": EDIT, "reviewer": CHECK}
RESEARCH = ("investigator", "reproducer")


@dataclass
class Blackboard:
    observations: list[dict[str, Any]] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    patches: list[PatchSnapshot] = field(default_factory=list)
    reviewed: str | None = None

    @property
    def current(self) -> str | None:
        return self.patches[-1].snapshot_id if self.patches else None

    def summary(self) -> dict[str, Any]:
        return {
            "observations": self.observations[-6:],
            "checks": [
                dict(check, stale=check["snapshot_id"] != self.current)
                for check in self.checks[-4:]
            ],
            "patches": [patch.snapshot_id for patch in self.patches],
        }

    def note(self, role: str, content: str) -> None:
        item = response_object(content)
        observation = {
            "role": role,
            "finding": str(item.get("finding", content)).strip()[:850],
            "paths": [str(path)[:200] for path in item.get("paths", [])[:8]]
            if isinstance(item.get("paths"), list)
            else [],
            "question": str(item.get("question", "")).strip()[:350],
        }
        if (
            any(observation[key] for key in ("finding", "paths", "question"))
            and observation not in self.observations
        ):
            self.observations.append(observation)


class BlackboardSolver:
    def __init__(self, cfg: ExperimentConfig, *, default_reserve: float = 0.40) -> None:
        self.cfg = cfg
        fraction = float(cfg.solver_params.get("reserve_for_repair", default_reserve))
        if not 0 <= fraction < 1:
            raise ValueError("reserve_for_repair must be in [0, 1).")
        self.reserve = int(cfg.max_tokens_per_task * fraction)

    def solve(self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext) -> RepoResult:
        start = time.monotonic()
        board = Blackboard()
        original = initial_instruction(task)
        status = "budget_limit"
        previous_role = ""
        unchanged = 0
        total_usage = Usage()
        forced_repair = False
        if self.reserve:
            ctx.tracer.emit(
                "budget_reserve",
                agent="coordinator",
                result={
                    "remaining_tokens": ctx.budget.remaining_tokens,
                    "reserved_tokens": self.reserve,
                },
            )
        while not ctx.budget.exhausted():
            before = board.summary()
            reserved = self.reserve if not board.patches else 0
            allowance = max(0, ctx.budget.remaining_tokens - reserved) if reserved else None
            if board.patches and len(board.patches) >= self.cfg.max_attempts:
                if board.reviewed == board.current:
                    status = "attempts_exhausted"
                    break
                role, reason = "reviewer", "Attempt limit reached."
            elif not board.patches and (
                forced_repair or allowance == 0 or ctx.budget.remaining_calls <= 2
            ):
                role, reason = "developer", "Reserve the remaining resources for repair."
                if reserved:
                    ctx.tracer.emit(
                        "budget_reserve",
                        agent="coordinator",
                        result={
                            "remaining_tokens": ctx.budget.remaining_tokens,
                            "reserved_tokens": reserved,
                        },
                    )
            else:
                coordinator = ctx.runtime.run(
                    role="coordinator",
                    prompt=repository_prompt("repo_blackboard_coordinator.md"),
                    instruction=render(
                        load_prompt("repo_blackboard_input.md"),
                        task=original,
                        board=json.dumps(before),
                    ),
                    workspace=workspace,
                    tools=(),
                    max_calls=1,
                    token_limit=allowance,
                )
                total_usage += coordinator.usage
                decision = response_object(coordinator.content)
                role, reason = str(decision.get("role", "")), str(decision.get("reason", ""))[:450]
                if coordinator.status == "budget_limit" and reserved:
                    role, reason = "developer", "The coordinator cannot use the repair reserve."
                    ctx.tracer.emit(
                        "budget_reserve",
                        agent="coordinator",
                        result={
                            "remaining_tokens": ctx.budget.remaining_tokens,
                            "reserved_tokens": reserved,
                        },
                    )
            if role == "reviewer" and (not board.patches or board.reviewed == board.current):
                role = ""
            if role not in ROLES or (
                role == previous_role and unchanged >= 2 and not forced_repair
            ):
                if board.patches and board.reviewed != board.current:
                    role = "reviewer"
                elif previous_role == "developer" and unchanged >= 2:
                    role = "investigator"
                else:
                    role = "developer"
                reason = "Select the next eligible role from the board."
            if (
                not board.patches
                and reserved
                and role in RESEARCH
                and ctx.budget.remaining_tokens <= reserved
            ):
                role, reason = "developer", "The repair reserve has been reached."
            ctx.tracer.emit(
                "role_assigned",
                agent="coordinator",
                result={"role": role, "reason": reason, "snapshot_id": board.current},
            )
            role_workspace = workspace
            if role in {"reviewer", "reproducer"}:
                role_workspace = workspace.fork(f"blackboard-{role}-{len(board.patches)}")
                if board.patches and not role_workspace.apply_patch(board.patches[-1].diff).ok:
                    status = "infra_error"
                    break
            response = ctx.runtime.run(
                role=role,
                prompt=repository_prompt(f"repo_blackboard_{role}.md"),
                instruction=render(
                    load_prompt("repo_blackboard_input.md"),
                    task=original,
                    board=json.dumps(board.summary()),
                ),
                workspace=role_workspace,
                tools=ROLES[role],
                max_calls=min(
                    5, max(0, ctx.budget.remaining_calls - (1 if role in RESEARCH else 0))
                ),
                token_limit=max(0, ctx.budget.remaining_tokens - reserved)
                if reserved and role in RESEARCH
                else None,
            )
            total_usage += response.usage
            status = response.status
            if role in RESEARCH and response.status == "budget_limit" and reserved:
                ctx.tracer.emit(
                    "budget_reserve",
                    agent="coordinator",
                    result={
                        "remaining_tokens": ctx.budget.remaining_tokens,
                        "reserved_tokens": reserved,
                    },
                )
            old_snapshot = board.current
            if role == "developer":
                for patch in response.submissions:
                    if len(board.patches) >= self.cfg.max_attempts:
                        break
                    if not any(
                        previous.snapshot_id == patch.snapshot_id for previous in board.patches
                    ):
                        board.patches.append(patch)
            board.note(role, response.content)
            check_snapshot = board.current if role == "reviewer" else old_snapshot
            # A developer can run checks before or after edits. Only the fresh review
            # is attributed to the submitted snapshot.
            if role != "developer":
                for check in public_checks(response):
                    item = dict(check, snapshot_id=check_snapshot)
                    if item not in board.checks:
                        board.checks.append(item)
            after = board.summary()
            ctx.tracer.emit("blackboard_updated", agent=role, result=after)
            if role == "reviewer":
                board.reviewed = board.current
                recent = [item for item in board.checks if item["snapshot_id"] == board.current]
                accepted = response_object(response.content).get("accept") is True
                if accepted and not any(
                    item["status"] in {"tests_failed", "timeout", "infra_error"} for item in recent
                ):
                    status = "complete"
                    break
            if status in {"llm_error", "timeout"} or (
                role == "developer" and status == "budget_limit"
            ):
                break
            unchanged = (unchanged + 1 if role == previous_role else 1) if before == after else 0
            previous_role = role
            if role in RESEARCH and status == "budget_limit":
                # A research allocation can be too small to fit even its input.
                # Bypass the coordinator on the next iteration.
                if not reserved or ctx.budget.remaining_tokens <= 0:
                    break
                forced_repair = True
            else:
                forced_repair = False
        result = solver_result(task, ctx, board.patches, start, status)
        result.usage = total_usage
        return result


@register_repo_solver("mas_blackboard")
def _blackboard(cfg: ExperimentConfig) -> BlackboardSolver:
    return BlackboardSolver(cfg)


@register_repo_solver("mas_blackboard_no_reserve")
def _without_reserve(cfg: ExperimentConfig) -> BlackboardSolver:
    return BlackboardSolver(cfg, default_reserve=0)
