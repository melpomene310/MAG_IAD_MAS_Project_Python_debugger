from pathlib import Path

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
    assert [row["actual_api_cost"] for row in rows] == [0.00012, 0.00002]


def test_shared_generation_failure_charges_the_request_only_once(monkeypatch, tmp_path):
    class Debate:
        def __init__(self, _cfg):
            pass

        def prepare_candidates(self, _task, _workspace, ctx):
            ctx.budget.record(Usage(input=100, calls=1, calls_without_usage=1), 150)
            raise OSError("Working copy unavailable.")

    fix = (FIXTURE / "fix.diff").read_text()
    monkeypatch.setattr(repo_runner, "make_repo_solver", Debate)
    monkeypatch.setattr(
        repo_runner,
        "DockerWorkspaces",
        lambda *_args, **_kw: FixtureWorkspaces(FIXTURE / "project", fix),
    )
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
    configs = [ExperimentConfig(solver=name) for name in repo_runner.DEBATE]
    rows = repo_runner._solve(task, configs, tmp_path, 0, object(), (1.0, 1.0, 1.0))
    assert [r["status"] for r in rows] == ["infra_error", "infra_error"]
    assert [r["cost"] for r in rows] == [0.0001, 0.0001]
    assert [r["accounted_api_cost"] for r in rows] == [0.00025, 0.0]
    assert [r["unknown_api_requests"] for r in rows] == [1, 0]


def test_resume_reserves_unrecorded_paid_episodes_once_per_configuration(tmp_path):
    import json

    trace = tmp_path / "trace.jsonl"
    base = {"event": "task_start", "dataset": "fixture", "task_id": "id", "repeat_idx": 0}
    started = [dict(base, solver=name) for name in repo_runner.DEBATE]
    trace.write_text("".join(json.dumps(row) + "\n" for row in [*started, started[0]]) + "{")
    configs = {name: ExperimentConfig(max_tokens_per_task=20_000) for name in repo_runner.DEBATE}
    assert repo_runner._unrecorded_cost_bound(trace, set(), configs, 1.0) == 0.04
    done = {repo_runner._key(row) for row in started}
    assert repo_runner._unrecorded_cost_bound(trace, done, configs, 1.0) == 0


def test_evaluation_input_fingerprint_detects_changes_outside_manifest(tmp_path):
    verifier = tmp_path / "tests"
    verifier.mkdir()
    tests = verifier / "test.sh"
    tests.write_text("first")
    task = PreparedRepo(
        "fixture",
        "example",
        "org/program",
        "revision",
        "Fix the problem.",
        ContainerSpec("local", "/workspace"),
        None,
        verifier,
    )
    before = repo_runner._evaluation_inputs_hash([task])
    assert repo_runner._evaluation_inputs_hash([task]) == before
    tests.write_text("different")
    assert repo_runner._evaluation_inputs_hash([task]) != before
