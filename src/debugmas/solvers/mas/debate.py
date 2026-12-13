"""Generate independent candidates, review them and arbitrate on public evidence."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass
from functools import partial
from typing import Any, Literal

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
    public_checks,
    record_restore,
    response_object,
    run_report,
    suite_outcome,
)
from debugmas.solvers.repository import initial_instruction, register_repo_solver, repository_prompt

SIDES = ("A", "B")
# Generate A/B, review A/B, share the revision budget, then arbitrate.
CUMULATIVE = (30, 60, 70, 80, 90, 90, 100)


@dataclass
class Candidate:
    patch: PatchSnapshot
    history: list[dict[str, Any]]
    checks: list[dict[str, Any]]
    review: dict[str, Any] | None = None


class DebateSolver:
    def __init__(
        self, _cfg: ExperimentConfig, *, default_mode: Literal["cross", "self"] = "cross"
    ) -> None:
        self.default_mode = default_mode

    def _stage(
        self,
        phase: int,
        ctx: RepoRunContext,
        workspace: RepoWorkspace,
        *,
        role: str,
        prompt: str,
        instruction: str,
        tools: tuple[str, ...],
        history: list[dict[str, Any]] | None = None,
        pending_revisions: int = 0,
        needs_arbiter: bool = True,
    ) -> AgentResponse:
        fraction = CUMULATIVE[phase] / 100
        cfg, budget = ctx.config, ctx.budget
        max_calls = budget.remaining_calls - (cfg.max_steps - int(cfg.max_steps * fraction))
        token_limit = budget.remaining_tokens - (
            cfg.max_tokens_per_task - int(cfg.max_tokens_per_task * fraction)
        )
        seconds = budget.remaining_time_s - cfg.task_timeout_s * (1 - fraction)
        if pending_revisions:
            # The arbiter makes one tool-free call. Return the other calls to the authors.
            max_calls = (budget.remaining_calls - int(needs_arbiter)) // pending_revisions
            if not needs_arbiter:
                token_limit, seconds = budget.remaining_tokens, budget.remaining_time_s
            token_limit //= pending_revisions
            seconds /= pending_revisions
        if max_calls <= 0 or token_limit <= 0 or seconds <= 0:
            return AgentResponse("", [], Usage(), "budget_limit")
        if phase in (2, 3):
            run = partial(run_report, ctx, decision="revise")
        elif phase in (0, 1):
            run = partial(ctx.runtime.run, edit_window=2)
        else:
            run = ctx.runtime.run
        return run(
            role=role,
            prompt=repository_prompt(prompt),
            instruction=instruction,
            workspace=workspace,
            tools=tools,
            max_calls=max_calls,
            token_limit=token_limit,
            time_limit_s=seconds,
            history=history,
        )

    def prepare_candidates(
        self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext
    ) -> dict[str, Any]:
        prepared = {}
        histories = {}
        submissions = []
        first_a = None
        usage = Usage()
        original = initial_instruction(task)
        for phase, side in enumerate(SIDES):
            if ctx.budget.exhausted():
                break
            work = workspace.fork(f"debate-proposal-{side}")
            role = f"agent_{side.lower()}"
            focus = load_prompt(f"repo_debate_focus_{side.lower()}.md")
            response = self._stage(
                phase,
                ctx,
                work,
                role=role,
                prompt="repo_debate_propose.md",
                instruction=render(
                    load_prompt("repo_debate_proposal_input.md"), task=original, focus=focus
                ),
                tools=EDIT,
            )
            usage += response.usage
            histories[side] = response.history
            if response.submissions:
                snapshots = response.submissions
                submissions.extend(asdict(patch) for patch in snapshots)
                if side == "A":
                    first_a = asdict(snapshots[0])
                candidate = Candidate(
                    snapshots[-1],
                    response.history,
                    public_checks(response, snapshot_id=snapshots[-1].snapshot_id),
                )
                prepared[side] = asdict(candidate)
        return {
            "candidates": prepared,
            "submissions": submissions,
            "first_a": first_a,
            "generation_usage": usage.to_dict(),
            "histories": histories,
        }

    def review_and_select(
        self,
        checkpoint: dict[str, Any],
        task: RepoTask,
        workspace: RepoWorkspace,
        ctx: RepoRunContext,
        *,
        review_mode: Literal["cross", "self"],
    ) -> RepoResult:
        start = time.monotonic()
        initial = {
            side: Candidate(PatchSnapshot(**data["patch"]), data["history"], data["checks"])
            for side, data in checkpoint["candidates"].items()
        }
        kept = [PatchSnapshot(**data) for data in checkpoint["submissions"]]
        first = checkpoint["first_a"]
        first_patch = PatchSnapshot(**first) if first is not None else None
        usage = Usage.from_dict(checkpoint["generation_usage"])
        candidate_work = {}
        final_candidates = {}
        for side in SIDES:
            if side not in initial:
                continue
            if ctx.budget.remaining_time_s <= 0:
                final_candidates[side] = initial[side]
                continue
            work = workspace.fork(f"debate-candidate-{side}")
            if work.apply_patch(initial[side].patch.diff).ok:
                candidate_work[side] = work
                final_candidates[side] = initial[side]

        original = initial_instruction(task)
        for index, side in enumerate(SIDES):
            if side not in candidate_work or ctx.budget.exhausted():
                continue
            opposite = SIDES[1 - index]
            reviewer = opposite if review_mode == "cross" else side
            role = f"agent_{reviewer.lower()}"
            candidate = initial[side]
            history = checkpoint["histories"].get(reviewer, [])
            details = {
                "review_mode": review_mode,
                "candidate": side,
                "reviewer": reviewer,
                "snapshot_id": candidate.patch.snapshot_id,
            }
            ctx.tracer.emit("review_started", agent=role, result=details)
            review = self._stage(
                index + 2,
                ctx,
                candidate_work[side],
                role=role,
                prompt="repo_debate_review.md",
                instruction=render(
                    load_prompt("repo_debate_public_input.md"),
                    task=original,
                    evidence=self._evidence({side: candidate}),
                ),
                tools=CHECK,
                history=history,
            )
            usage += review.usage
            checks = public_checks(review, history_size=len(history))
            decision = response_object(review.content)
            revise = decision.get("revise")
            report = {
                **details,
                "status": review.status,
                "revise": revise
                if review.status == "complete" and isinstance(revise, bool)
                else None,
                "finding": str(decision.get("finding") or "")[:1200],
                "checks": checks[-2:],
            }
            ctx.tracer.emit(
                "review_completed",
                agent=role,
                result=report,
            )
            final_candidates[side] = Candidate(
                candidate.patch, candidate.history, [*candidate.checks, *checks], report
            )

        pending = sum(
            1 for c in final_candidates.values() if c.review and c.review["revise"] is True
        )
        for index, side in enumerate(SIDES):
            if side not in final_candidates or ctx.budget.exhausted():
                continue
            candidate = final_candidates[side]
            report = candidate.review
            if report is None:
                continue
            if report["revise"] is not True:
                ctx.tracer.emit(
                    "candidate_revised",
                    agent=f"agent_{side.lower()}",
                    result={
                        "candidate": side,
                        "snapshot_id": candidate.patch.snapshot_id,
                        "changed": False,
                        "reason": report["finding"] or report["status"],
                    },
                )
                continue
            revised = self._stage(
                index + 4,
                ctx,
                candidate_work[side],
                role=f"agent_{side.lower()}",
                prompt="repo_debate_revise.md",
                instruction=render(
                    load_prompt("repo_debate_public_input.md"),
                    task=original,
                    evidence=json.dumps(
                        {
                            "restored_snapshot": candidate.patch.snapshot_id,
                            "diff": candidate.patch.diff[:8000],
                            "critique": report,
                        }
                    ),
                ),
                tools=EDIT,
                history=candidate.history,
                pending_revisions=pending,
                needs_arbiter=len(final_candidates) == 2,
            )
            pending -= 1
            usage += revised.usage
            patch = revised.submissions[-1] if revised.submissions else candidate.patch
            changed = patch.snapshot_id != candidate.patch.snapshot_id
            kept.extend(revised.submissions)
            if changed:
                checks = public_checks(
                    revised,
                    history_size=len(candidate.history),
                    snapshot_id=patch.snapshot_id,
                )
                final_candidates[side] = Candidate(patch, revised.history, checks, report)
            ctx.tracer.emit(
                "candidate_revised",
                agent=f"agent_{side.lower()}",
                result={
                    "candidate": side,
                    "snapshot_id": patch.snapshot_id,
                    "changed": changed,
                    "status": revised.status,
                    "finding": revised.content[:1200],
                },
            )

            if (
                changed
                and suite_outcome(final_candidates[side].checks) == "tests_failed"
                and suite_outcome(candidate.checks) == "ok"
            ):
                record_restore(
                    ctx, f"agent_{side.lower()}", patch.snapshot_id, candidate.patch.snapshot_id
                )
                final_candidates[side] = candidate

        selected = next(iter(final_candidates), None)
        reason = "Fallback to the first available candidate in A/B order."
        if len(final_candidates) == 2 and not ctx.budget.exhausted():
            arbiter = self._stage(
                6,
                ctx,
                workspace,
                role="arbiter",
                prompt="repo_debate_arbiter.md",
                instruction=render(
                    load_prompt("repo_debate_public_input.md"),
                    task=original,
                    evidence=self._evidence(final_candidates),
                ),
                tools=(),
            )
            usage += arbiter.usage
            choice = response_object(arbiter.content)
            side = choice.get("candidate")
            if isinstance(side, str) and side in final_candidates:
                selected, reason = side, str(choice.get("reason", ""))[:1200]
        if selected and suite_outcome(final_candidates[selected].checks) == "tests_failed":
            for other, alternative in final_candidates.items():
                if suite_outcome(alternative.checks) == "ok":
                    record_restore(
                        ctx,
                        "arbiter",
                        final_candidates[selected].patch.snapshot_id,
                        alternative.patch.snapshot_id,
                    )
                    selected, reason = other, "Only this candidate passed the same public suite."
                    break
        final_patch = final_candidates[selected].patch if selected is not None else None
        if final_patch is not None:
            ctx.tracer.emit(
                "arbiter_selected",
                agent="arbiter",
                result={
                    "candidate": selected,
                    "snapshot_id": final_patch.snapshot_id,
                    "reason": reason,
                },
            )
        return RepoResult(
            task.task_id,
            ctx.config.solver,
            "submitted"
            if final_patch
            else ("budget_limit" if ctx.budget.exhausted() else "no_patch"),
            first_patch=first_patch,
            final_patch=final_patch,
            candidates=kept,
            usage=usage,
            wall_time_s=time.monotonic() - start,
        )

    @staticmethod
    def _evidence(candidates: dict[str, Candidate]) -> str:
        return json.dumps(
            {
                side: {
                    "snapshot_id": candidate.patch.snapshot_id,
                    "diff": candidate.patch.diff[:8000],
                    "checks": candidate.checks[-4:],
                    "review": dict(
                        candidate.review,
                        stale=candidate.review["snapshot_id"] != candidate.patch.snapshot_id,
                    )
                    if candidate.review
                    else None,
                }
                for side, candidate in candidates.items()
            }
        )

    def solve(self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext) -> RepoResult:
        start = time.monotonic()
        checkpoint = self.prepare_candidates(task, workspace, ctx)
        encoded = json.dumps(checkpoint, sort_keys=True, ensure_ascii=False).encode()
        key = hashlib.sha256(encoded).hexdigest()
        ctx.tracer.emit("checkpoint_saved", result={"checkpoint_id": key})
        ctx.tracer.emit(
            "checkpoint_restored",
            result={"checkpoint_id": key, "generation_solver": ctx.config.solver},
        )
        mode = ctx.config.solver_params.get("review_mode", self.default_mode)
        if mode not in ("cross", "self"):
            raise ValueError("review_mode must be cross or self.")
        result = self.review_and_select(checkpoint, task, workspace, ctx, review_mode=mode)
        result.wall_time_s = time.monotonic() - start
        return result


@register_repo_solver("mas_debate")
def _debate(cfg: ExperimentConfig) -> DebateSolver:
    return DebateSolver(cfg)


@register_repo_solver("mas_debate_self_review")
def _self_review(cfg: ExperimentConfig) -> DebateSolver:
    return DebateSolver(cfg, default_mode="self")
