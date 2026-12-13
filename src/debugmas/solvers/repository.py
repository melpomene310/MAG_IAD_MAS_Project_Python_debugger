"""Registration and shared helpers for repository solvers."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

from debugmas.config import ExperimentConfig, load_prompt, render
from debugmas.contracts.repository import (
    PatchSnapshot,
    RepoResult,
    RepoRunContext,
    RepoSolver,
    RepoTask,
)

_FACTORY = TypeVar("_FACTORY", bound=Callable[[ExperimentConfig], RepoSolver])
_REGISTRY: dict[str, Callable[[ExperimentConfig], RepoSolver]] = {}


def register_repo_solver(name: str) -> Callable[[_FACTORY], _FACTORY]:
    def register(factory: _FACTORY) -> _FACTORY:
        if name in _REGISTRY:
            raise ValueError(f"Duplicate repository solver: {name}")
        _REGISTRY[name] = factory
        return factory

    return register


def make_repo_solver(cfg: ExperimentConfig) -> RepoSolver:
    from debugmas.solvers import mas, repo_baselines  # noqa: F401

    if cfg.solver not in _REGISTRY:
        choices = ", ".join(sorted(_REGISTRY))
        raise ValueError(f"Unknown repository solver '{cfg.solver}'. Available: {choices}.")
    return _REGISTRY[cfg.solver](cfg)


def repository_prompt(role_prompt: str) -> str:
    """Combine the same repair rules with each solver's role instructions."""
    return f"{load_prompt('repo_repair_policy.md').strip()}\n\n{load_prompt(role_prompt).strip()}"


def initial_instruction(task: RepoTask) -> str:
    return render(
        load_prompt("repo_task.md"),
        problem_statement=task.problem_statement,
        tree_summary=task.tree_summary,
        public_tests=" ".join(task.public_test_commands) or "No public test command configured.",
    )


def solver_result(
    task: RepoTask,
    ctx: RepoRunContext,
    candidates: list[PatchSnapshot],
    started: float,
    status: str,
) -> RepoResult:
    return RepoResult(
        task_id=task.task_id,
        solver=ctx.config.solver,
        status="submitted" if status == "complete" and candidates else status,
        first_patch=candidates[0] if candidates else None,
        final_patch=candidates[-1] if candidates else None,
        candidates=candidates,
        wall_time_s=time.monotonic() - started,
    )
