"""Offline behavior and trace tests for the repository MAS variants."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from debugmas.config import ExperimentConfig
from debugmas.contracts.repository import RepoRunContext, RepoTask
from debugmas.experiment.repo_smoke import FIXTURE, _model, smoke
from debugmas.experiment.tracing import EventSink, TaskTracer
from debugmas.llm.fake import FakeLLM
from debugmas.runtime.agent import Runtime
from debugmas.runtime.budget import Budget
from debugmas.sandbox.repo_fixture import FixtureWorkspaces
from debugmas.solvers.repository import make_repo_solver

TASK = RepoTask(
    "repo_mini_discount", "fixture", "debugmas/repo_mini", "Fix the line discount.", "", ()
)
FIX = (FIXTURE / "fix.diff").read_text()


def context(config, replies):
    model = FakeLLM(replies)
    budget = Budget(config.max_tokens_per_task, config.max_steps, config.task_timeout_s)
    sink = EventSink()
    tracer = TaskTracer(sink, "run", TASK.task_id, config.solver)
    return RepoRunContext(Runtime(model, budget, tracer), budget, tracer, config, 0), sink


def assignment(role, **usage):
    return {"content": json.dumps({"role": role}), "usage": usage or {"input": 100, "output": 50}}


def submission(diff):
    return {
        "tool_calls": [
            {"name": "apply_patch", "arguments": {"diff": diff}},
            {"name": "submit", "arguments": {}},
        ]
    }


@pytest.mark.parametrize(
    "solver",
    ["mas_blackboard", "mas_blackboard_no_reserve", "mas_debate", "mas_debate_self_review"],
)
def test_all_mas_variants_close_the_offline_fixture(tmp_path: Path, solver: str):
    result, passed = smoke(solver, tmp_path)
    assert passed and result.final_patch is not None
    trace = tmp_path / result.trace_id / "trace.jsonl"
    events = list(map(json.loads, trace.read_text().splitlines()))
    if solver.startswith("mas_blackboard"):
        roles = [e["result"]["role"] for e in events if e["event"] == "role_assigned"]
        assert roles == ["investigator", "reproducer", "developer", "reviewer"]
        board = next(
            e["result"]
            for e in events
            if e["event"] == "blackboard_updated" and e["agent"] == "developer"
        )
        assert board["checks"][0]["stale"] is True
    else:
        mode = "self" if solver.endswith("_self_review") else "cross"
        reviews = [e["result"] for e in events if e["event"] == "review_started"]
        assert [(r["candidate"], r["reviewer"], r["review_mode"]) for r in reviews] == (
            [("A", "A", mode), ("B", "B", mode)]
            if mode == "self"
            else [("A", "B", mode), ("B", "A", mode)]
        )
        assert result.first_patch is not None and result.first_patch.diff != result.final_patch.diff
        assert any(e["event"] == "arbiter_selected" for e in events)


@pytest.mark.parametrize("reserve", [True, False])
def test_blackboard_uses_repair_reserve_without_another_coordinator_call(reserve):
    solver = "mas_blackboard" if reserve else "mas_blackboard_no_reserve"
    cfg = ExperimentConfig(solver=solver, max_tokens_per_task=20_000)
    responses = [assignment("investigator", input=12_000)]
    if not reserve:
        responses += [{"content": '{"finding":"Wrong denominator."}'}, assignment("developer")]
    responses += [
        submission(FIX),
        {"content": '{"finding":"Fixed."}'},
        assignment("reviewer"),
        {"tool_calls": [{"name": "run_public_tests", "arguments": {}}]},
        {"content": '{"accept":true,"finding":"Validated."}'},
    ]
    ctx, sink = context(cfg, responses)
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        result = make_repo_solver(cfg).solve(TASK, pool.create(), ctx)
    assert result.final_patch is not None
    roles = [e["result"]["role"] for e in sink.events if e["event"] == "role_assigned"]
    assert roles == (
        ["developer", "reviewer"] if reserve else ["investigator", "developer", "reviewer"]
    )
    assert any(e["event"] == "budget_reserve" for e in sink.events) is reserve


def test_rejected_blackboard_patch_is_revised_and_old_test_marked_stale():
    exact = "    return total - percentage_discount(total, percent)"
    wrong = exact + " * 2"
    bad = FIX.replace("+" + exact, "+" + wrong)
    revision = FIX.replace(
        "-    return total - percentage_discount(unit_price, percent)", "-" + wrong
    )
    check = {"tool_calls": [{"name": "run_public_tests", "arguments": {}}]}
    cfg = ExperimentConfig(solver="mas_blackboard")
    responses = [
        assignment("developer"),
        submission(bad),
        {"content": "{}"},
        assignment("reviewer"),
        check,
        {"content": '{"accept":false,"finding":"Double discount."}'},
        assignment("developer"),
        submission(revision),
        {"content": "{}"},
        assignment("reviewer"),
        check,
        {"content": '{"accept":true,"finding":"Validated."}'},
    ]
    ctx, sink = context(cfg, responses)
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        result = make_repo_solver(cfg).solve(TASK, pool.create(), ctx)
    assert result.first_patch is not None and result.final_patch is not None
    assert result.first_patch != result.final_patch and len(result.candidates) == 2
    checks = [e["result"]["checks"] for e in sink.events if e["event"] == "blackboard_updated"][-1]
    assert [(check["status"], check["stale"]) for check in checks] == [
        ("tests_failed", True),
        ("ok", False),
    ]


def test_debate_round_trips_candidates_and_preserves_a_missing_first_patch():
    cfg = ExperimentConfig(solver="mas_debate")
    ctx, sink = context(
        cfg, [{"content": "No candidate A."}, submission(FIX), {"content": "Candidate B."}]
    )
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        work = pool.create()
        solver = make_repo_solver(cfg)
        checkpoint = json.loads(json.dumps(solver.prepare_candidates(TASK, work, ctx)))
        assert work.get_diff().output == "" and set(checkpoint["candidates"]) == {"B"}
        ctx, sink = context(cfg, [{"content": '{"revise":false,"finding":"Keep the candidate."}'}])
        result = solver.review_and_select(checkpoint, TASK, work, ctx, review_mode="cross")
    assert result.first_patch is None and result.final_patch is not None
    assert all(e["agent"] != "arbiter" for e in sink.events if e["event"] == "llm_call")


def test_debate_unfinished_arbiter_defaults_to_a():
    cfg = ExperimentConfig(solver="mas_debate")
    replies = _model(cfg.solver, FIX, TASK.task_id).script[:6]
    replies += [{"content": '{"revise":false}'}, {"content": '{"revise":false}'}, {"content": "{}"}]
    ctx, _ = context(cfg, replies)
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        result = make_repo_solver(cfg).solve(TASK, pool.create(), ctx)
    assert result.first_patch is not None and result.final_patch == result.first_patch


def test_stage_deadline_is_restored_even_on_error():
    budget = Budget(10_000, 10, 30)
    with pytest.raises(RuntimeError), budget.time_box(0.5):
        assert 0 < budget.remaining_time_s <= 0.5
        raise RuntimeError("stage interrupted")
    assert budget.remaining_time_s > 20


def test_paired_debate_reviews_the_same_candidates_with_the_reviewers_own_histories():
    cfg = ExperimentConfig(solver="mas_debate")
    proposal_replies = _model(cfg.solver, FIX, TASK.task_id).script[:6]
    generation, _ = context(cfg, proposal_replies)
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        solver = make_repo_solver(cfg)
        checkpoint = solver.prepare_candidates(TASK, pool.create(), generation)
        serialized = json.dumps(checkpoint)
        for mode, own_history in (("cross", "Candidate B"), ("self", "Candidate A")):
            ctx, sink = context(
                cfg, [{"content": '{"revise":false}'}] * 2 + [{"content": '{"candidate":"B"}'}]
            )
            result = solver.review_and_select(
                json.loads(serialized), TASK, pool.create(), ctx, review_mode=mode
            )
            first_review = ctx.runtime.model.calls[0]["messages"]
            assert any(
                message["role"] == "assistant" and own_history in (message.get("content") or "")
                for message in first_review
            )
            first_assignment = next(
                e["result"] for e in sink.events if e["event"] == "review_started"
            )
            assert (
                first_assignment["snapshot_id"]
                == checkpoint["candidates"]["A"]["patch"]["snapshot_id"]
            )
            assert result.first_patch is not None and result.final_patch is not None


def test_debate_replace_text_invalidates_pre_edit_checks():
    check = {"name": "run_public_tests", "arguments": {}}
    edit = {
        "name": "replace_text",
        "arguments": {
            "path": "shop/pricing.py",
            "old": "percentage_discount(unit_price, percent)",
            "new": "percentage_discount(total, percent)",
        },
    }
    cfg = ExperimentConfig(solver="mas_debate")
    ctx, _ = context(
        cfg,
        [
            {"tool_calls": [check, edit, check, {"name": "submit", "arguments": {}}]},
            {"content": "Candidate A."},
            {"content": "No candidate B."},
        ],
    )
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        checkpoint = make_repo_solver(cfg).prepare_candidates(TASK, pool.create(), ctx)
    assert [row["status"] for row in checkpoint["candidates"]["A"]["checks"]] == ["ok"]


def test_debate_records_public_checks_for_the_submitted_snapshot_only():
    correct = "    return total - percentage_discount(total, percent)"
    later_edit = FIX.replace(
        "-    return total - percentage_discount(unit_price, percent)", "-" + correct
    )
    later_edit = later_edit.replace("+" + correct, "+" + correct + " * 2")
    check = {"tool_calls": [{"name": "run_public_tests", "arguments": {}}]}
    cfg = ExperimentConfig(solver="mas_debate")
    replies = [
        submission(FIX),
        check,
        {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": later_edit}}]},
        check,
        {"content": "The last edit was not submitted."},
        {"content": "No candidate B."},
    ]
    ctx, sink = context(cfg, replies)
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        solver = make_repo_solver(cfg)
        checkpoint = solver.prepare_candidates(TASK, pool.create(), ctx)

    assert [row["status"] for row in checkpoint["candidates"]["A"]["checks"]] == ["ok"]
    assert any(
        e.get("tool") == "run_public_tests" and e["result"]["status"] == "tests_failed"
        for e in sink.events
    )
