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


def test_optional_null_uses_default_and_required_arguments_still_validate():
    fix = (FIXTURE / "fix.diff").read_text()
    with FixtureWorkspaces(FIXTURE / "project", fix) as fixtures:
        work = fixtures.create()
        result, _ = invoke(
            work, "read_file", {"path": "shop/pricing.py", "start": None, "end": None}
        )
        assert result["ok"] and "percentage_discount" in result["output"]
        missing, _ = invoke(work, "read_file", {"end": None})
        invalid, _ = invoke(work, "read_file", {"path": None})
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
