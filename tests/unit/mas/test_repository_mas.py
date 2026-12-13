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
    ["mas_blackboard", "mas_blackboard_no_evidence", "mas_debate", "mas_debate_self_review"],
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
@pytest.mark.parametrize("solver", ["mas_blackboard", "mas_blackboard_no_evidence"])
def test_blackboard_uses_repair_reserve_without_another_coordinator_call(reserve, solver):
    cfg = ExperimentConfig(
        solver=solver,
        max_tokens_per_task=20_000,
        solver_params={"reserve_for_repair": 0.4 if reserve else 0.0},
    )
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


@pytest.mark.parametrize("with_checks", [True, False])
def test_debate_unfinished_arbiter_defaults_to_a_unless_public_tests_show_a_regression(with_checks):
    cfg = ExperimentConfig(solver="mas_debate")
    replies = _model(cfg.solver, FIX, TASK.task_id).script[:6]
    if not with_checks:
        replies = [replies[i] for i in (0, 2, 3, 5)]
    replies += [{"content": '{"revise":false}'}, {"content": '{"revise":false}'}, {"content": "{}"}]
    ctx, _ = context(cfg, replies)
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        result = make_repo_solver(cfg).solve(TASK, pool.create(), ctx)
    assert result.first_patch is not None
    assert result.final_patch == (result.candidates[1] if with_checks else result.first_patch)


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


def read_price():
    return {"tool_calls": [{"name": "read_file", "arguments": {"path": "shop/pricing.py"}}]}


def solve_with_script(config, replies):
    ctx, sink = context(config, replies)
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        result = make_repo_solver(config).solve(TASK, pool.create(), ctx)
    return result, ctx, sink.events


@pytest.mark.parametrize("final", ['{"finding":"Use the subtotal."}', "{}"])
def test_investigator_last_call_is_a_report_and_missing_evidence_has_a_fallback(final):
    replies = [
        assignment("investigator"),
        *[read_price() for _ in range(4)],
        {"content": final},
        assignment("investigator"),
        submission(FIX),
        {"content": '{"finding":"Done."}'},
        assignment("reviewer"),
        {"content": '{"accept":true,"finding":"OK."}'},
    ]
    result, ctx, events = solve_with_script(ExperimentConfig(solver="mas_blackboard"), replies)
    assert not ctx.runtime.model.calls[5]["tools"]
    assert [e["result"]["role"] for e in events if e["event"] == "role_assigned"] == [
        "investigator",
        "developer",
        "reviewer",
    ]
    developer = ctx.runtime.model.calls[7]["messages"][-1]["content"]
    assert ("Use the subtotal." if final != "{}" else "percentage_discount") in developer
    assert "shop/pricing.py" in developer
    assert result.final_patch is not None
    assert ctx.budget.calls == result.usage.calls == len(replies)


@pytest.mark.parametrize("solver", ["mas_blackboard", "mas_blackboard_no_evidence"])
def test_research_cannot_consume_calls_for_the_first_edit_and_review(solver):
    config = ExperimentConfig(solver=solver, max_steps=15)
    replies = [assignment("investigator"), read_price(), {"content": '{"finding":"Subtotal."}'}]
    replies += [
        submission(FIX),
        {"content": "{}"},
        assignment("reviewer"),
        {"content": '{"accept":true,"finding":"OK."}'},
    ]
    result, ctx, events = solve_with_script(config, replies)
    assert not ctx.runtime.model.calls[2]["tools"]
    start = next(e for e in events if e["event"] == "role_call" and e["agent"] == "developer")
    assert start["step"] == 4
    assert result.final_patch and ctx.budget.calls <= config.max_steps


def test_new_research_requires_a_new_hypothesis_and_passes_it_to_the_specialist():
    config = ExperimentConfig(solver="mas_blackboard")
    investigate = {"content": '{"role":"investigator","hypothesis":"Check rounding."}'}
    replies = [
        assignment("investigator"),
        {"content": '{"finding":"Subtotal."}'},
        investigate,
        {"content": '{"finding":"Rounding is correct."}'},
        investigate,
        submission(FIX),
        {"content": '{"finding":"Done."}'},
        assignment("reviewer"),
        {"content": '{"accept":true,"finding":"OK."}'},
    ]
    result, ctx, events = solve_with_script(config, replies)
    assert "Check rounding." in ctx.runtime.model.calls[3]["messages"][-1]["content"]
    roles = [e["result"]["role"] for e in events if e["event"] == "role_assigned"]
    assert roles == ["investigator", "investigator", "developer", "reviewer"]
    assert result.final_patch is not None


@pytest.mark.parametrize("solver", ["mas_debate", "mas_debate_self_review"])
def test_debate_reserves_a_verdict_call_and_arbiter_sees_both_reviews(solver):
    config = ExperimentConfig(solver=solver)
    replies = []
    for _ in range(2):
        replies += [submission(FIX), *[read_price() for _ in range(7)], {"content": "Done."}]
    for side in "AB":
        replies += [
            read_price(),
            read_price(),
            {"content": json.dumps({"revise": False, "finding": "Checked " + side})},
        ]
    replies += [{"content": '{"candidate":"B"}'}]
    result, ctx, events = solve_with_script(config, replies)
    calls = ctx.runtime.model.calls
    assert all(not calls[i]["tools"] for i in [20, 23])
    evidence = calls[-1]["messages"][-1]["content"]
    assert "Checked A" in evidence and "Checked B" in evidence
    assert result.final_patch.author == "agent_b"
    assert ctx.budget.calls == result.usage.calls == 25
    assert all(
        e["result"]["status"] == "complete" for e in events if e["event"] == "review_completed"
    )


def test_arbiter_can_distinguish_critique_of_a_superseded_debate_patch():
    cfg = ExperimentConfig(solver="mas_debate")
    result, ctx, _ = solve_with_script(cfg, _model(cfg.solver, FIX, TASK.task_id).script)
    evidence = ctx.runtime.model.calls[-1]["messages"][-1]["content"]
    assert "Candidate A double-counts the discount." in evidence
    assert result.first_patch.snapshot_id in evidence and result.final_patch.snapshot_id in evidence
    assert '"stale": true' in evidence


def test_bad_blackboard_verdict_is_not_approval():
    replies = [
        assignment("developer"),
        submission(FIX),
        {"content": "{}"},
        assignment("reviewer"),
        {"content": '{"accept":"false"}'},
        {"content": "{}"},
    ]
    result, ctx, events = solve_with_script(ExperimentConfig(solver="mas_blackboard"), replies)
    review = [e["result"]["review"] for e in events if e["event"] == "blackboard_updated"][-1]
    assert result.final_patch is not None
    assert review["accept"] is None and review["status"] == "invalid_report"
    assert ctx.budget.calls == len(replies) and not ctx.runtime.model.calls[-1]["tools"]


def test_debate_invalid_review_does_not_trigger_a_blind_rewrite():
    cfg = ExperimentConfig(solver="mas_debate")
    replies = _model(cfg.solver, FIX, TASK.task_id).script[:6]
    replies += [
        {"content": '{"revise":"no"}'},
        {"content": "{}"},
        {"content": '{"revise":false}'},
        {"content": '{"candidate":"B"}'},
    ]
    result, ctx, events = solve_with_script(cfg, replies)
    reports = [e["result"] for e in events if e["event"] == "review_completed"]
    assert [r["revise"] for r in reports] == [None, False]
    assert "invalid_report" in ctx.runtime.model.calls[-1]["messages"][-1]["content"]
    assert ctx.budget.calls == len(replies)
    assert result.final_patch.author == "agent_b"


def test_research_report_cannot_spend_the_reserved_tokens():
    cfg = ExperimentConfig(solver="mas_blackboard", max_tokens_per_task=30_000)
    first = {**read_price(), "usage": {"input": 17_750, "output": 100}}
    replies = [
        assignment("investigator"),
        first,
        submission(FIX),
        {"content": "{}"},
        assignment("reviewer"),
        {"content": '{"accept":true}'},
    ]
    result, ctx, events = solve_with_script(cfg, replies)
    assert [e["agent"] for e in events if e["event"] == "role_call"][:3] == [
        "coordinator",
        "investigator",
        "developer",
    ]
    assert "percentage_discount" in ctx.runtime.model.calls[2]["messages"][-1]["content"]
    assert ctx.budget.calls == result.usage.calls == len(replies)
    assert result.final_patch is not None


def break_discount():
    correct = "    return total - percentage_discount(total, percent)"
    revision = FIX.replace(
        "-    return total - percentage_discount(unit_price, percent)", "-" + correct
    )
    return revision.replace("+" + correct, "+" + correct + " * 2")


def public_test(**args):
    return {"tool_calls": [{"name": "run_public_tests", "arguments": args}]}


@pytest.mark.parametrize("solver", ["mas_blackboard", "mas_blackboard_no_evidence"])
def test_blackboard_preserves_a_known_passing_patch_if_the_next_one_breaks_public_tests(solver):
    cfg = ExperimentConfig(solver=solver, max_attempts=2)
    replies = [
        assignment("developer"),
        submission(FIX),
        public_test(),
        {"content": "{}"},
        assignment("reviewer"),
        {"content": '{"accept":false,"finding":"Check the discount twice."}'},
        assignment("developer"),
        submission(break_discount()),
        {"content": "{}"},
        public_test(),
        {"content": '{"accept":false,"finding":"A regression."}'},
    ]
    result, ctx, events = solve_with_script(cfg, replies)
    assert "Fixture: checks passed" in ctx.runtime.model.calls[5]["messages"][-1]["content"]
    assert len(result.candidates) == 2 and result.candidates[-1] != result.first_patch
    assert result.final_patch == result.first_patch
    assert any(e["event"] == "candidate_restored" for e in events)


@pytest.mark.parametrize("solver", ["mas_debate", "mas_debate_self_review"])
def test_debate_does_not_replace_a_passing_candidate_with_a_known_regression(solver):
    replies = [
        submission(FIX),
        public_test(),
        {"content": "A."},
        {"content": "No B."},
        {"content": '{"revise":true,"finding":"Try twice."}'},
        submission(break_discount()),
        public_test(),
        {"content": "Done."},
    ]
    result, _, events = solve_with_script(ExperimentConfig(solver=solver), replies)
    assert len(result.candidates) == 2 and result.candidates[-1] != result.first_patch
    assert result.final_patch == result.first_patch
    assert any(e["event"] == "candidate_restored" for e in events)


@pytest.mark.parametrize("partial", [False, True])
def test_debate_arbiter_only_overruled_by_comparable_full_test_results(partial):
    bad = FIX.replace(
        "+    return total - percentage_discount(total, percent)",
        "+    return total - percentage_discount(total, percent) * 2",
    )
    check = public_test(targets=["tests/test_cart.py"]) if partial else public_test()
    replies = [
        submission(bad),
        check,
        {"content": "A."},
        submission(FIX),
        public_test(),
        {"content": "B."},
        {"content": '{"revise":false}'},
        {"content": '{"revise":false}'},
        {"content": '{"candidate":"A"}'},
    ]
    result, _, _ = solve_with_script(ExperimentConfig(solver="mas_debate"), replies)
    assert result.final_patch.author == ("agent_a" if partial else "agent_b")


def test_recovered_debate_patch_retains_only_checks_after_the_last_edit():
    cfg = ExperimentConfig(solver="mas_debate", max_steps=10)
    edit = {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": FIX}}]}
    ctx, _ = context(cfg, [public_test(), edit, public_test(), {"content": "No B."}])
    with FixtureWorkspaces(FIXTURE / "project", FIX) as pool:
        checkpoint = make_repo_solver(cfg).prepare_candidates(TASK, pool.create(), ctx)
    assert [c["status"] for c in checkpoint["candidates"]["A"]["checks"]] == ["ok"]


def test_developer_does_not_start_a_repair_from_an_unsubmitted_draft():
    cfg = ExperimentConfig(solver="mas_blackboard", max_attempts=2)
    edit = {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": break_discount()}}]}
    replies = [
        assignment("developer"),
        submission(FIX),
        edit,
        {"content": "{}"},
        assignment("reviewer"),
        {"content": '{"accept":false}'},
        assignment("developer"),
        submission(break_discount()),
        {"content": "{}"},
        {"content": '{"accept":true}'},
    ]
    result, _, events = solve_with_script(cfg, replies)
    assert len(result.candidates) == 2
    assert all(e["result"]["ok"] for e in events if e.get("tool") == "apply_patch")


@pytest.mark.parametrize("solver", ["mas_blackboard", "mas_debate"])
def test_idle_author_gets_a_bounded_edit_window_then_can_test_again(solver):
    cfg = ExperimentConfig(solver=solver)
    if solver == "mas_blackboard":
        replies = [assignment("developer")] + [read_price()] * 6
        ending = [assignment("reviewer"), {"content": '{"accept":true}'}]
    else:
        replies = [read_price()] * 7
        ending = [{"content": "No B."}, {"content": '{"revise":false}'}]
    result, ctx, events = solve_with_script(
        cfg, replies + [submission(FIX), public_test()] + ending
    )

    def allowed(i):
        return {t["function"]["name"] for t in ctx.runtime.model.calls[i]["tools"]}

    assert "run_reproducer" in allowed(6)
    assert allowed(7) == {"read_file", "get_diff", "apply_patch", "replace_text", "submit"}
    assert "run_public_tests" in allowed(8)
    assert sum(e["event"] == "edit_window" for e in events) == 1
    assert result.final_patch is not None


def test_single_agent_keeps_all_tools_in_the_last_calls():
    cfg = ExperimentConfig(solver="single_agent", max_steps=4)
    result, ctx, events = solve_with_script(
        cfg, [read_price(), read_price(), public_test(), submission(FIX)]
    )
    assert ctx.runtime.model.calls[0]["tools"] == ctx.runtime.model.calls[-1]["tools"]
    assert not any(e["event"] == "edit_window" for e in events)
    assert result.final_patch is not None


def test_conflicting_checks_or_a_broken_reproducer_do_not_force_selection():
    from debugmas.solvers.mas.repo_shared import suite_outcome

    assert (
        suite_outcome(
            [{"full_suite": True, "status": "ok"}, {"full_suite": True, "status": "tests_failed"}]
        )
        is None
    )
    assert (
        suite_outcome(
            [
                {"full_suite": False, "status": "tests_failed"},
                {"full_suite": True, "status": "timeout"},
            ]
        )
        is None
    )


def test_a1_only_hides_direct_research_evidence_from_the_developer(monkeypatch):
    # Tool durations and deadline counters also appear in the model's history.
    monkeypatch.setattr("time.monotonic", lambda: 10.0)
    monkeypatch.setattr(Budget, "remaining_time_s", property(lambda self: self.time_limit_s))
    replies = [
        assignment("investigator"),
        read_price(),
        {"content": '{"finding":"LOCALIZATION_X"}'},
        assignment("reproducer"),
        public_test(),
        {"content": '{"finding":"CHECK_Y"}'},
        {"content": '{"role":"developer","reason":"Use the subtotal."}'},
        submission(FIX),
        {"content": '{"finding":"Edited."}'},
        assignment("reviewer"),
        {"content": '{"accept":true}'},
    ]
    full, ablated = [
        solve_with_script(ExperimentConfig(solver=solver), replies)
        for solver in ("mas_blackboard", "mas_blackboard_no_evidence")
    ]
    calls, other = (run[1].runtime.model.calls for run in (full, ablated))
    assert calls[:7] == other[:7] and calls[9:] == other[9:]
    assert calls[7]["tools"] == other[7]["tools"]
    for run, shared in ((full, True), (ablated, False)):
        result, ctx, events = run
        request = ctx.runtime.model.calls[7]["messages"][-1]["content"]
        assert "Use the subtotal." in request and result.final_patch is not None
        for marker in [
            "LOCALIZATION_X",
            "shop/pricing.py",
            "CHECK_Y",
            "Fixture: defect reproduced",
        ]:
            assert (marker in request) is shared
            assert marker in ctx.runtime.model.calls[10]["messages"][-1]["content"]
        [info] = [e["result"] for e in events if e["event"] == "developer_context"]
        assert info["research_available"] == 3
        assert info["research_received"] == (3 if shared else 0)
        [reserve] = [e["result"] for e in events if e["event"] == "budget_reserve"]
        assert reserve["reserved_tokens"] == 120_000


@pytest.mark.parametrize("both", [False, True])
def test_debate_assigns_spare_calls_to_requested_revisions_without_losing_arbiter(both):
    replies = []
    for _ in range(2):
        replies += [submission(FIX), *[read_price() for _ in range(7)], {"content": "Done."}]
    for revise in (True, both):
        replies += [
            read_price(),
            read_price(),
            {"content": json.dumps({"revise": revise, "finding": "Check the subtotal."})},
        ]
    # After 24 requests, one belongs to the arbiter. The authors can spend five.
    replies += [read_price() for _ in range(5)]
    replies += [{"content": '{"candidate":"B"}'}]
    result, ctx, events = solve_with_script(ExperimentConfig(solver="mas_debate"), replies)
    calls = [e["agent"] for e in events if e["event"] == "role_call"]
    assert calls[24:] == ["agent_a"] * (2 if both else 5) + ["agent_b"] * (3 if both else 0) + [
        "arbiter"
    ]
    assert "diff --git" in ctx.runtime.model.calls[24]["messages"][-1]["content"]
    assert result.final_patch.author == "agent_b"
    assert ctx.budget.calls == result.usage.calls == 30
