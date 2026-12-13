"""Score submitted snapshots in pristine containers with dataset verifiers."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

from debugmas.contracts.repository import ToolResult
from debugmas.data.repo_tasks import PreparedRepo
from debugmas.sandbox.repo_docker import (
    Container,
    Containers,
    DockerFailure,
    DockerWorkspaces,
    bounded_check,
)


@dataclass(frozen=True)
class Grade:
    status: str
    passed: bool
    detail: str = ""


def _harbor(task: PreparedRepo, container: Container) -> Grade:
    assert task.tests_dir is not None
    container.checked("mkdir", "-p", "/tests", "/logs/verifier", repo=False)
    container.copy_in(f"{task.tests_dir}/.", "/tests/")
    result = bounded_check(container, ("bash", "/tests/test.sh"), None, task.spec.check_timeout_s)
    reward = (container.read_output("/logs/verifier/reward.txt") or "").strip()
    if reward not in {"0", "1"}:
        return Grade("infra_error", False, result.stdout[-3000:])
    detail = container.read_output("/logs/verifier/report.json")
    if detail is None:
        return Grade("infra_error", False, result.stdout[-3000:])
    return Grade("graded", reward == "1", detail)


_SMITH_SUMMARY = """
print("DEBUGMAS_GRADE", json.dumps({
    "exit": int(code),
    "target_passed": sum(results.get(t) == "passed" for t in targets),
    "target_failed": sum(results.get(t) == "failed" for t in targets),
    "regression_passed": sum(results.get(t) == "passed" for t in regressions),
    "observed": len(selected.intersection(results)),
}))
"""


_SMITH_PYTEST_CHECK = (
    """import json, sys, pytest
targets, regressions = map(set, json.load(sys.stdin))
selected = targets | regressions
results = {}

class Observer:
    def pytest_runtest_logreport(self, report):
        if report.nodeid not in selected:
            return
        if report.failed or report.skipped:
            results[report.nodeid] = report.outcome
        elif report.when == 'call':
            results.setdefault(report.nodeid, report.outcome)

code = pytest.main(['-q', '-o', 'addopts=', '--tb=line', '-p', 'no:cacheprovider'],
                   plugins=[Observer()])
"""
    + _SMITH_SUMMARY
)


_SMITH_UNITTEST_CHECK = (
    """import json, runpy, sys, unittest
targets, regressions = map(set, json.load(sys.stdin))
selected = targets | regressions
results = {}

class Observer(unittest.TextTestResult):
    def record(self, test, outcome):
        # SWE-smith stores unittest's older display IDs.
        test_id = test.id()
        class_id, method = test_id.rsplit(".", 1)
        results[test_id] = outcome
        results[f"{method} ({class_id})"] = outcome
        results[f"{method} ({test_id})"] = outcome
        if description := test.shortDescription():
            results[description] = outcome

    def addSuccess(self, test):
        super().addSuccess(test)
        self.record(test, "passed")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.record(test, "failed")

    def addError(self, test, err):
        super().addError(test, err)
        self.record(test, "failed")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.record(test, "skipped")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.record(test, "failed")

unittest.TextTestRunner.resultclass = Observer
script = sys.argv[1]
sys.argv[:] = [script, "-v"]
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as exc:
    code = exc.code or 0
else:
    code = 0
"""
    + _SMITH_SUMMARY
)


def _smith(task: PreparedRepo, container: Container, *, preflight_empty: bool) -> Grade:
    targets = len(task.fail_to_pass)
    regressions = len(task.pass_to_pass)
    if not targets or not regressions:
        return Grade("infra_error", False, "Missing SWE-smith target or regression tests.")
    command = ("python", "-c", _SMITH_PYTEST_CHECK)
    if task.unittest_script:
        command = ("python", "-c", _SMITH_UNITTEST_CHECK, task.unittest_script)
    result = bounded_check(
        container,
        command,
        json.dumps([task.fail_to_pass, task.pass_to_pass]),
        task.spec.check_timeout_s,
    )
    marker = next(
        (
            line.removeprefix("DEBUGMAS_GRADE ")
            for line in result.stdout.splitlines()
            if line.startswith("DEBUGMAS_GRADE ")
        ),
        None,
    )
    if marker is None:
        return Grade("infra_error", False, result.stdout[-3000:])
    data = json.loads(marker)
    if data["exit"] not in (0, 1) or data["observed"] != len(
        set(task.fail_to_pass) | set(task.pass_to_pass)
    ):
        status = "infra_error" if preflight_empty or data["exit"] in (3, 4) else "graded"
        return Grade(status, False, marker)
    if preflight_empty and (
        data["regression_passed"] != regressions or data["target_failed"] != targets
    ):
        return Grade("infra_error", False, marker)
    return Grade(
        "graded",
        data["target_passed"] == targets and data["regression_passed"] == regressions,
        marker,
    )


def grade(task: PreparedRepo, diff: str | None, *, control_empty: bool = False) -> Grade:
    if not diff and not control_empty:
        return Grade("no_patch", False, "No submitted candidate.")
    try:
        with Containers(task.spec) as pool, pool.temporary() as container:
            pool.prepare(container, archive=task.spec.source_archive, clean_git=False)
            if diff:
                applied = container.execute("git", "apply", "-", stdin=diff)
                if applied.returncode:
                    return Grade("invalid_patch", False, applied.stderr[-3000:])
            if task.tests_dir is not None:
                return _harbor(task, container)
            return _smith(task, container, preflight_empty=control_empty)
    except (DockerFailure, OSError, subprocess.TimeoutExpired) as exc:
        return Grade("infra_error", False, str(exc)[-3000:])


def check_public(task: PreparedRepo) -> ToolResult:
    """Run the same public command and clean checkout that the solvers will see."""
    try:
        with DockerWorkspaces(task.spec, remaining_s=lambda: 120) as pool:
            return pool.create().run_public_tests()
    except (DockerFailure, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return ToolResult(False, str(exc)[-1000:], "infra_error")


def validate_task(task: PreparedRepo) -> dict:
    empty = grade(task, None, control_empty=True)
    reference = task.reference.read_text() if task.reference is not None else None
    if reference is None and task.dataset == "swe-smith":
        reference = _smith_reverse_patch(task)
    fixed = (
        grade(task, reference)
        if reference
        else Grade("infra_error", False, "Missing reference patch.")
    )
    public = check_public(task) if task.tests_dir and task.spec.public_tests else None
    return {
        "dataset": task.dataset,
        "task_id": task.task_id,
        "validated": empty.status == "graded"
        and not empty.passed
        and fixed.passed
        and (task.tests_dir is None or (public is not None and public.ok)),
        "public": public,
        "empty": empty,
        "reference": fixed,
    }


def _smith_reverse_patch(task: PreparedRepo) -> str | None:
    if not task.spec.initial_patch:
        return None
    # In a disposable container, capture the reversal as a real unified diff.
    try:
        with DockerWorkspaces(task.spec, remaining_s=lambda: 60) as pool:
            workspace = pool.create()
            reversed_patch = workspace.run("git", "apply", "-R", "-", stdin=task.spec.initial_patch)
            return workspace.submit().diff if not reversed_patch.returncode else None
    except (DockerFailure, OSError, subprocess.TimeoutExpired, ValueError):
        return None
