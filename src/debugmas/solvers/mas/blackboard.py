"""Coordinate repository specialists through a versioned public blackboard."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from debugmas.config import ExperimentConfig, load_prompt, render
from debugmas.contracts.repository import (
    AgentResponse,
    PatchSnapshot,
    RepoResult,
    RepoRunContext,
    RepoTask,
    RepoWorkspace,
)
from debugmas.llm.usage import Usage
from debugmas.solvers.mas.repo_shared import (
    CHECK,
    EDIT,
    READ,
    public_checks,
    read_evidence,
    record_restore,
    response_object,
    run_report,
    suite_outcome,
)
from debugmas.solvers.repository import (
    initial_instruction,
    register_repo_solver,
    repository_prompt,
    solver_result,
)

ROLES = {"investigator": READ, "reproducer": CHECK, "developer": EDIT, "reviewer": CHECK}
RESEARCH = ("investigator", "reproducer")
RESEARCH_CALLS = 5
EDIT_CALLS = 8
REVIEW_CALLS = 4
REPAIR_CALLS = EDIT_CALLS + REVIEW_CALLS


@dataclass
class Blackboard:
    observations: list[dict[str, Any]] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    patches: list[PatchSnapshot] = field(default_factory=list)
    review: dict[str, Any] | None = None

    @property
    def needs_review(self) -> bool:
        return bool(self.patches) and (
            self.review is None or self.review["snapshot_id"] != self.current
        )

    @property
    def current(self) -> str | None:
        return self.patches[-1].snapshot_id if self.patches else None

    def summary(self, *, include_research: bool = True) -> dict[str, Any]:
        def visible(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [item for item in items if include_research or item["role"] not in RESEARCH]

        return {
            "observations": visible(self.observations[-6:]),
            "review": dict(self.review, stale=self.needs_review) if self.review else None,
            "checks": [
                dict(check, stale=check["snapshot_id"] != self.current)
                for check in visible(self.checks[-4:])
            ],
            "patches": [patch.snapshot_id for patch in self.patches],
        }

    def note(self, role: str, response: AgentResponse) -> None:
        item = response_object(response.content)
        evidence = read_evidence(response) if role in RESEARCH else []
        observation = {
            "role": role,
            "snapshot_id": self.current,
            "finding": str(item.get("finding") or "").strip()[:850],
            "paths": [str(path)[:200] for path in item.get("paths", [])[:8]]
            if isinstance(item.get("paths"), list)
            else [],
            "question": str(item.get("question", "")).strip()[:350],
        }
        if evidence:
            observation["evidence"] = evidence
            for record in evidence:
                if record["path"] and record["path"] not in observation["paths"]:
                    observation["paths"].append(record["path"])
        if (
            evidence or any(observation[key] for key in ("finding", "paths", "question"))
        ) and observation not in self.observations:
            self.observations.append(observation)

    def record_checks(
        self, role: str, snapshot_id: str | None, checks: list[dict[str, Any]]
    ) -> None:
        for check in checks:
            item = dict(check, role=role, snapshot_id=snapshot_id)
            if item not in self.checks:
                self.checks.append(item)

    def outcome(self, snapshot_id: str | None) -> str | None:
        return suite_outcome([c for c in self.checks if c["snapshot_id"] == snapshot_id])


class BlackboardSolver:
    def __init__(self, cfg: ExperimentConfig, *, share_research: bool = True) -> None:
        self.cfg = cfg
        self.share_research = share_research
        fraction = float(cfg.solver_params.get("reserve_for_repair", 0.40))
        if not 0 <= fraction < 1:
            raise ValueError("reserve_for_repair must be in [0, 1).")
        self.reserve = int(cfg.max_tokens_per_task * fraction)

    def solve(self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext) -> RepoResult:
        start = time.monotonic()
        board = Blackboard()
        original = initial_instruction(task)
        status = "budget_limit"
        hypotheses: dict[tuple[str, str | None], set[str]] = {}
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

        def instruction(assignment: dict[str, Any]) -> str:
            view = board.summary()
            if assignment.get("role") == "developer":
                counts = {
                    key: sum(item["role"] in RESEARCH for item in view[key])
                    for key in ("observations", "checks")
                }
                if not self.share_research:
                    view = board.summary(include_research=False)
                ctx.tracer.emit(
                    "developer_context",
                    agent="developer",
                    result={
                        "snapshot_id": board.current,
                        "research_available": sum(counts.values()),
                        "research_received": sum(counts.values()) if self.share_research else 0,
                        "share_research": self.share_research,
                    },
                )
            return render(
                load_prompt("repo_blackboard_input.md"),
                task=original,
                board=json.dumps(view),
                assignment=json.dumps(assignment),
            )

        while not ctx.budget.exhausted():
            reserved = self.reserve if not board.patches else 0
            allowance = max(0, ctx.budget.remaining_tokens - reserved) if reserved else None
            attempts_exhausted = len(board.patches) >= self.cfg.max_attempts
            if attempts_exhausted and not board.needs_review:
                status = "attempts_exhausted"
                break
            hypothesis = ""
            if board.needs_review and (
                attempts_exhausted or ctx.budget.remaining_calls <= REVIEW_CALLS
            ):
                role, reason = "reviewer", "pending_review"
            elif not board.needs_review and (
                forced_repair or allowance == 0 or ctx.budget.remaining_calls <= REPAIR_CALLS
            ):
                role, reason = "developer", "repair_budget"
            else:
                coordinator = ctx.runtime.run(
                    role="coordinator",
                    prompt=repository_prompt("repo_blackboard_coordinator.md"),
                    instruction=instruction(
                        {
                            "repair_calls": REPAIR_CALLS,
                            "tested_hypotheses": {
                                r: sorted(hypotheses.get((r, board.current), set()))
                                for r in RESEARCH
                            },
                        }
                    ),
                    workspace=workspace,
                    tools=(),
                    max_calls=1,
                    token_limit=allowance,
                )
                total_usage += coordinator.usage
                if coordinator.status in {"timeout", "llm_error"}:
                    status = coordinator.status
                    break
                decision = response_object(coordinator.content)
                role = str(decision.get("role", ""))
                reason = str(decision.get("reason", ""))[:450]
                if board.needs_review and role != "reviewer":
                    role, reason = "reviewer", "pending_review"
                elif not board.needs_review and (role not in ROLES or role == "reviewer"):
                    role, reason = "developer", "fallback"
                if role in RESEARCH:
                    hypothesis = str(decision.get("hypothesis") or "").strip()[:450]
                    key = " ".join(hypothesis.casefold().split())
                    seen = hypotheses.setdefault((role, board.current), set())
                    if (
                        ctx.budget.remaining_calls <= REPAIR_CALLS
                        or ctx.budget.remaining_tokens <= reserved
                    ):
                        role, reason = "developer", "repair_budget"
                    elif seen and (not key or key in seen):
                        role, reason = (
                            "developer",
                            "repeated_hypothesis",
                        )
                    else:
                        seen.add(key)

            remaining = ctx.budget.remaining_calls
            if ctx.budget.exhausted():
                status = "budget_limit"
                break
            if role in RESEARCH:
                calls = min(RESEARCH_CALLS, remaining - REPAIR_CALLS)
            elif role == "reviewer":
                calls = min(REVIEW_CALLS, remaining)
            else:
                calls = min(EDIT_CALLS, max(1, remaining - REVIEW_CALLS))
            assignment = {
                "role": role,
                "reason": reason,
                "snapshot_id": board.current,
                "max_calls": calls,
            }
            if role in RESEARCH:
                assignment["hypothesis"] = hypothesis
            ctx.tracer.emit("role_assigned", agent="coordinator", result=assignment)
            role_workspace = workspace
            if board.patches or role in {"reviewer", "reproducer"}:
                role_workspace = workspace.fork(f"blackboard-{role}-{len(board.patches)}")
                if board.patches and not role_workspace.apply_patch(board.patches[-1].diff).ok:
                    status = "infra_error"
                    break
            run = (
                partial(ctx.runtime.run, edit_window=2)
                if role == "developer"
                else partial(run_report, ctx, decision="accept" if role == "reviewer" else None)
            )
            response = run(
                role=role,
                prompt=repository_prompt(f"repo_blackboard_{role}.md"),
                instruction=instruction(assignment),
                workspace=role_workspace,
                tools=ROLES[role],
                max_calls=calls,
                token_limit=ctx.budget.remaining_tokens - reserved
                if reserved and role in RESEARCH
                else None,
            )
            total_usage += response.usage
            status = response.status
            if role == "developer":
                for patch in response.submissions:
                    if len(board.patches) >= self.cfg.max_attempts:
                        break
                    if not any(
                        previous.snapshot_id == patch.snapshot_id for previous in board.patches
                    ):
                        board.patches.append(patch)
                    board.record_checks(
                        role,
                        patch.snapshot_id,
                        public_checks(response, snapshot_id=patch.snapshot_id),
                    )
            else:
                board.record_checks(role, board.current, public_checks(response))
            board.note(role, response)
            if role == "reviewer":
                verdict = response_object(response.content).get("accept")
                valid = status == "complete" and isinstance(verdict, bool)
                failed = any(
                    item["snapshot_id"] == board.current
                    and item["full_suite"]
                    and item["status"] == "tests_failed"
                    for item in board.checks
                )
                board.review = {
                    "snapshot_id": board.current,
                    "status": status,
                    "accept": verdict and not failed if valid else None,
                }
            ctx.tracer.emit("blackboard_updated", agent=role, result=board.summary())
            if role == "reviewer" and board.review["accept"] is not False:
                break
            if status in {"llm_error", "timeout"} or (
                role == "developer" and status == "budget_limit" and not response.submissions
            ):
                break
            forced_repair = role in RESEARCH and status == "budget_limit"
        if status == "complete" and not board.patches:
            status = "no_patch"
        result = solver_result(task, ctx, board.patches, start, status)
        if result.final_patch and board.outcome(board.current) == "tests_failed":
            for prior in reversed(board.patches[:-1]):
                if board.outcome(prior.snapshot_id) == "ok":
                    record_restore(
                        ctx, "coordinator", result.final_patch.snapshot_id, prior.snapshot_id
                    )
                    result.final_patch = prior
                    break
        result.usage = total_usage
        return result


@register_repo_solver("mas_blackboard")
def _blackboard(cfg: ExperimentConfig) -> BlackboardSolver:
    return BlackboardSolver(cfg)


@register_repo_solver("mas_blackboard_no_evidence")
def _without_research_notes(cfg: ExperimentConfig) -> BlackboardSolver:
    return BlackboardSolver(cfg, share_research=False)
