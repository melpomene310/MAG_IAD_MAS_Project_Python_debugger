from pathlib import Path

import pytest

from debugmas.experiment.repo_smoke import FIXTURE, smoke
from debugmas.runtime.budget import Budget
from debugmas.sandbox.repo_fixture import FixtureWorkspaces
from debugmas.tools.repository import invoke


@pytest.mark.parametrize("solver", ["repo_example", "workflow", "single_agent"])
def test_offline_smoke(solver: str, tmp_path: Path):
    result, passed = smoke(solver, tmp_path)
    assert passed
    assert result.first_patch is not None
    assert result.final_patch is not None
    assert result.usage.calls
    assert (tmp_path / result.trace_id / "trace.jsonl").is_file()


def test_independent_workspaces():
    fix = (FIXTURE / "fix.diff").read_text()
    with FixtureWorkspaces(FIXTURE / "project", fix) as fixtures:
        base = fixtures.create()
        other = base.fork("independent")
        assert base.apply_patch(fix).ok
        candidate = base.submit()
        assert candidate.diff
        assert other.get_diff().output == ""
        assert other.apply_patch(candidate.diff).ok
        assert other.submit().snapshot_id == candidate.snapshot_id
        for invalid in ("../fix.diff", ".git/config", "/etc/passwd"):
            with pytest.raises(ValueError):
                base.read_file(invalid)


def test_one_budget_and_stage_caps():
    budget = Budget(12, 2, 60)
    assert budget.allocate(estimated_input=8, max_output=4, role_remaining=8) == 0
    assert budget.remaining_calls == 2
    assert budget.allocate(estimated_input=8, max_output=8, role_remaining=12) == 4
    assert budget.remaining_calls == 1


def test_budget_uses_provider_cost_when_available():
    from debugmas.llm.usage import Usage

    budget = Budget(12, 4, 60)
    budget.record(Usage(input=5, calls=1), 5, provider_cost=0.003)
    budget.record(Usage(output=5, calls=1), 5)
    assert budget.usd((2.0, 2.0, 2.0)) == pytest.approx(0.00301)
    assert budget.provider_priced_usage.calls == 1


def test_replace_text_requires_a_single_match_and_can_be_replayed():
    fix = (FIXTURE / "fix.diff").read_text()
    with FixtureWorkspaces(FIXTURE / "project", fix) as fixtures:
        work = fixtures.create()
        assert work.replace_text("shop/pricing.py", "total", "subtotal").status == "invalid"
        assert not work.get_diff().output
        assert work.replace_text(
            "shop/pricing.py",
            "percentage_discount(unit_price, percent)",
            "percentage_discount(total, percent)",
        ).ok
        candidate = work.submit()
        clone = work.fork("independent")
        assert clone.apply_patch(candidate.diff.replace("@@ -3,4 +3,4 @@", "@@ -3,99 +3,99 @@")).ok
        assert clone.submit().diff == candidate.diff
        with pytest.raises(ValueError):
            clone.replace_text("../fix.diff", "a", "b")


def test_workflow_next_repair_receives_the_rejected_edit(monkeypatch, tmp_path):
    from debugmas.experiment import repo_smoke
    from debugmas.llm.fake import FakeLLM

    fx = (FIXTURE / "fix.diff").read_text()
    chat = FakeLLM(
        [
            {"content": "Check the discount subtotal."},
            {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": "not a Git diff"}}]},
            {"content": "The edit was rejected."},
            {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": fx}}]},
            {"content": "Patched."},
            {"content": "ACCEPT"},
        ]
    )
    monkeypatch.setattr(repo_smoke, "_model", lambda *_args: chat)
    result, passed = repo_smoke.smoke("workflow", tmp_path)
    assert passed and result.final_patch is not None
    assert (
        "previous repair did not produce a new candidate"
        in chat.calls[3]["messages"][-1]["content"]
    )
    assert "No valid patches" in chat.calls[3]["messages"][-1]["content"]


def test_workflow_reserves_locator_handoff_and_shows_current_diff(monkeypatch, tmp_path):
    from debugmas.experiment import repo_smoke
    from debugmas.llm.fake import FakeLLM

    fx = (FIXTURE / "fix.diff").read_text()
    chat = FakeLLM(
        [
            {"tool_calls": [{"name": "read_file", "arguments": {"path": "shop/pricing.py"}}]}
            for _ in range(4)
        ]
        + [
            {"content": "The discount uses the unit price in shop/pricing.py."},
            {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": fx}}]},
            {"content": "Patched the subtotal calculation."},
            {"content": "ACCEPT"},
        ]
    )
    monkeypatch.setattr(repo_smoke, "_model", lambda *_args: chat)
    result, passed = repo_smoke.smoke("workflow", tmp_path)

    assert passed and result.final_patch is not None
    assert len(chat.calls) == 8
    handoff = chat.calls[4]
    assert handoff["tools"] == []
    assert handoff["messages"][-2]["role"] == "tool"
    assert "Finish the investigation" in handoff["messages"][-1]["content"]
    assert "uses the unit price in shop/pricing.py" in chat.calls[5]["messages"][-1]["content"]
    review = chat.calls[7]["messages"][-1]["content"]
    assert "Original public checks\ntests_failed" in review
    assert "Candidate public checks\nok" in review
    assert "+    return total - percentage_discount(total, percent)" in review


@pytest.mark.parametrize("separator", [" ", ": "])
def test_workflow_keeps_candidate_when_green_checks_do_not_cover_defect(
    monkeypatch, tmp_path, separator
):
    from debugmas.contracts.repository import ToolResult
    from debugmas.experiment import repo_smoke
    from debugmas.llm.fake import FakeLLM

    create = FixtureWorkspaces.create

    def green_checks(fixtures, name="fixture"):
        space = create(fixtures, name)
        space.run_public_tests = lambda: ToolResult(True, "Unrelated public tests passed.", "ok")
        return space

    monkeypatch.setattr(FixtureWorkspaces, "create", green_checks)
    patch = (FIXTURE / "fix.diff").read_text()
    chat = FakeLLM(
        [
            {"content": "Read the price calculation."},
            {"tool_calls": [{"name": "apply_patch", "arguments": {"diff": patch}}]},
            {"content": "Use the subtotal."},
            {"content": f"UNVERIFIED{separator}No public check exercises multiple quantities."},
        ]
    )
    monkeypatch.setattr(repo_smoke, "_model", lambda *_args: chat)
    result, passed = repo_smoke.smoke("workflow", tmp_path)
    assert passed
    assert result.status == "review_unverified"
    assert len(chat.calls) == 4
    review = chat.calls[-1]["messages"][-1]["content"]
    assert "Original public checks\nok\nUnrelated public tests passed." in review
    assert "Candidate public checks\nok\nUnrelated public tests passed." in review
    assert result.final_patch is not None


def test_optional_null_allowed_only_for_local_models_and_required_arguments_still_validate():
    fix = (FIXTURE / "fix.diff").read_text()
    with FixtureWorkspaces(FIXTURE / "project", fix) as fixtures:
        work = fixtures.create()
        args = {"path": "shop/pricing.py", "start": None, "end": None}
        strict, _ = invoke(work, "read_file", args)
        assert strict == {"ok": False, "status": "invalid", "output": "Invalid tool arguments."}
        result, _ = invoke(work, "read_file", args, local_model=True)
        assert result["ok"] and "percentage_discount" in result["output"]
        missing, _ = invoke(work, "read_file", {"end": None}, local_model=True)
        invalid, _ = invoke(work, "read_file", {"path": None}, local_model=True)
        assert missing["status"] == invalid["status"] == "invalid"
        assert "path" in missing["output"] and "path" in invalid["output"]


def test_apply_patch_normalizes_hunk_counts_and_requires_matching_context():
    fix = (FIXTURE / "fix.diff").read_text()
    almost_valid = fix.replace("@@ -3,4 +3,4 @@", "@@ -3,9 +3,2 @@").rstrip("\n")
    with FixtureWorkspaces(FIXTURE / "project", fix) as fixtures:
        work = fixtures.create()
        assert not work.apply_patch(
            almost_valid.replace("total = unit_price", "total = missing")
        ).ok
        assert work.get_diff().output == ""
        assert work.apply_patch(almost_valid).ok
        assert work.run_public_tests().ok


def test_docker_smoke_uses_the_container_verdict_for_an_alternative_patch(monkeypatch, tmp_path):
    from debugmas.contracts.repository import PatchSnapshot, RepoResult
    from debugmas.experiment import repo_smoke

    alternative = PatchSnapshot("alt", "An alternative verified patch.", "example", 1)
    result = RepoResult("repo_mini_discount", "repo_example", "submitted", final_patch=alternative)
    monkeypatch.setattr(repo_smoke, "_docker_smoke", lambda *_: result)
    saved, passed = repo_smoke.smoke("repo_example", tmp_path, docker=True)
    assert passed and saved.final_patch == alternative
