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


def test_real_debate_pair_shares_generation_and_provider_cost(monkeypatch, tmp_path):
    from debugmas.config import CONFIGS_DIR, load_experiment_config, load_prompt
    from debugmas.experiment.repo_smoke import _model
    from debugmas.llm.fake import FakeLLM
    from debugmas.sandbox.repo_fixture import patch_body

    class PricedFixture(FakeLLM):
        def chat(self, messages, tools=None):
            reply = super().chat(messages, tools)
            reply.raw_usage = {"cost": 0.001}
            return reply

    fix = (FIXTURE / "fix.diff").read_text()
    task = PreparedRepo(
        "fixture",
        "repo_mini_discount",
        "org/program",
        "revision",
        "Fix the discount.",
        ContainerSpec("local", "/workspace"),
        None,
        None,
    )
    base = load_experiment_config(CONFIGS_DIR / "repo" / "experiment.yaml")
    configs = [repo_runner._solver_config(base, name) for name in repo_runner.DEBATE]
    cross, self_review = [_model(cfg.solver, fix, task.task_id).script for cfg in configs]
    assert cross[:6] == self_review[:6]
    model = PricedFixture(cross + self_review[6:])
    monkeypatch.setattr(
        repo_runner,
        "DockerWorkspaces",
        lambda *_args, **_kw: FixtureWorkspaces(FIXTURE / "project", fix),
    )
    monkeypatch.setattr(
        repo_runner, "grade", lambda _, diff: Grade("graded", patch_body(diff) == patch_body(fix))
    )
    rows = repo_runner._solve(task, configs, tmp_path, 0, model, (1.0, 1.0, 1.0))
    assert len(model.calls) == len(model.script)
    assert rows[0]["checkpoint_id"] == rows[1]["checkpoint_id"]
    assert rows[0]["first_patch"] == rows[1]["first_patch"]
    assert all(row["final_grade"]["passed"] for row in rows)
    assert [row["cost"] for row in rows] == pytest.approx(
        [len(cross) * 0.001, len(self_review) * 0.001]
    )
    assert sum(row["actual_api_cost"] for row in rows) == pytest.approx(len(model.calls) * 0.001)
    policy = load_prompt("repo_repair_policy.md").strip()
    for call in model.calls:
        assert call["messages"][0]["content"].startswith(policy)
        tools = {tool["function"]["name"] for tool in call["tools"]}
        assert ("replace_text" in tools) == ("apply_patch" in tools)
