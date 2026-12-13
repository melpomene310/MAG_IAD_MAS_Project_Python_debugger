from pathlib import Path

import pytest

from debugmas.config import ExperimentConfig
from debugmas.contracts.repository import RepoResult
from debugmas.data.repo_tasks import PreparedRepo
from debugmas.eval.repo_grader import Grade
from debugmas.experiment import repo_runner
from debugmas.experiment.repo_smoke import FIXTURE
from debugmas.llm.usage import Usage
from debugmas.sandbox.repo_docker import ContainerSpec
from debugmas.sandbox.repo_fixture import FixtureWorkspaces


def test_debate_uses_one_generation_and_matched_continuations(monkeypatch, tmp_path: Path):
    fix = (FIXTURE / "fix.diff").read_text()
    events = []

    class Debate:
        def __init__(self, cfg):
            self.cfg = cfg

        def prepare_candidates(self, task, workspace, ctx):
            events.append(("generation", ctx.budget.remaining_calls))
            ctx.budget.calls += 1
            ctx.budget.record(Usage(input=100, calls=1), 100)
            return {"diff": fix, "history": ["shared initial state"]}

        def review_and_select(self, checkpoint, task, workspace, ctx, *, review_mode):
            events.append((review_mode, ctx.budget.remaining_calls, checkpoint["history"].copy()))
            checkpoint["history"].append(review_mode)
            ctx.budget.calls += 1
            ctx.budget.record(Usage(output=20, calls=1), 20)
            branch = workspace.fork(review_mode)
            assert branch.apply_patch(checkpoint["diff"]).ok
            snapshot = branch.submit()
            return RepoResult(
                task.task_id,
                self.cfg.solver,
                "submitted",
                snapshot,
                snapshot,
                [snapshot],
            )

    monkeypatch.setattr(repo_runner, "make_repo_solver", Debate)
    monkeypatch.setattr(
        repo_runner,
        "DockerWorkspaces",
        lambda *_args, **_kw: FixtureWorkspaces(FIXTURE / "project", fix),
    )
    monkeypatch.setattr(repo_runner, "grade", lambda *_args: Grade("graded", True))

    task = PreparedRepo(
        "fixture",
        "example",
        "org/program",
        "revision",
        "Fix the problem.",
        ContainerSpec("local", "/workspace"),
        None,
        None,
    )
    configs = [
        ExperimentConfig(solver=solver, solver_params={"review_mode": mode})
        for solver, mode in zip(repo_runner.DEBATE, ("cross", "self"), strict=True)
    ]
    rows = repo_runner._solve(task, configs, tmp_path, 0, object(), (1.0, 1.0, 1.0))
    assert events == [
        ("generation", 30),
        ("cross", 29, ["shared initial state"]),
        ("self", 29, ["shared initial state"]),
    ]
    assert rows[0]["checkpoint_id"] == rows[1]["checkpoint_id"]
    assert rows[0]["first_patch"]["snapshot_id"] == rows[1]["first_patch"]["snapshot_id"]
    assert [row["usage"]["total"] for row in rows] == [120, 120]
    assert [row["actual_api_cost"] for row in rows] == pytest.approx([0.00012, 0.00002])
