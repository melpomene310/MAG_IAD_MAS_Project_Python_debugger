import hashlib
import json

import pytest

from debugmas.data.repo_tasks import ARTIFACTS, CONTROLS, file_hash, read_manifest
from debugmas.experiment.repo_runner import _key, _read_rows, _write_rows
from debugmas.report.repo_report import summarize

REBENCH = "swe-rebench-v2.1"


def test_final_manifest_cannot_be_loaded_as_dev(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"split": "test", "tasks": []}))
    with pytest.raises(ValueError, match="only accepts dev"):
        read_manifest(path, final=False)


def test_only_frozen_bugs_are_used():
    from debugmas.config import REPO_ROOT, load_experiment_config

    config = load_experiment_config(REPO_ROOT / "configs/repo/experiment.yaml")
    study = config.repository_study
    path = REPO_ROOT / study.manifest
    assert file_hash(path) == study.manifest_sha256
    manifest = json.loads(path.read_text())
    tasks = manifest["tasks"]
    assert len(tasks) == len({row["task_id"] for row in tasks}) == study.tasks_per_dataset == 15
    assert study.repeats == 1
    assert len({row["repo"] for row in tasks}) == 11
    assert sum(row["cohort"] == "new" for row in tasks) == 8
    assert sum(row["cohort"] == "previous" for row in tasks) == 7
    assert {row["dataset"] for row in tasks} == {REBENCH}
    assert not {row["repo"] for row in tasks}.intersection(manifest["dev_repos"])
    for row in tasks:
        assert row["public_tests"] and not row["quality_flags"]
        assert row["validated"] and row["validation"] == CONTROLS
        assert set(row["files_sha256"]) == set(ARTIFACTS)
        assert "@sha256:" in row["image"]


@pytest.mark.parametrize(
    "override,reason",
    [
        ({"dataset": "other"}, "not permitted"),
        ({"public_tests": []}, "public checks"),
        ({"quality_flags": ["flaky"]}, "quality flags"),
        ({"validation": {**CONTROLS, "public_status": "tests_failed"}}, "record validation"),
        ({"repo": "ORG/dev"}, "overlap"),
    ],
)
def test_unfit_tasks_are_rejected_before_loading_files(tmp_path, override, reason):
    row = {
        "repo": "org/test",
        "dataset": REBENCH,
        "task_id": "task",
        "validated": True,
        "validation": CONTROLS,
        "public_tests": ["pytest"],
        **override,
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"split": "test", "dev_repos": ["org/dev"], "tasks": [row]}))
    with pytest.raises(ValueError, match=reason):
        read_manifest(path, final=True)


def test_api_failures_and_paired_outcomes_are_separate_from_grading():
    left = {
        **_episode(),
        "status": "llm_error",
        "usage": {"total": 25, "failed_calls": 2, "calls": 3},
    }
    right = {
        **_episode(),
        "solver": "single_agent",
        "final_grade": {"status": "graded", "passed": True},
    }
    report = summarize([left, right])
    workflow = next(row for row in report["diagnostics"] if row["solver"] == "workflow")
    assert workflow["model_calls"] == 5
    assert workflow["api_errors"] == 1
    assert workflow["failed_calls"] == 2
    assert workflow["infra_errors"] == 0
    assert report["comparisons"][0]["paired_episodes"] == {
        "both": 0,
        "left_only": 0,
        "right_only": 1,
        "neither": 0,
    }


def _episode() -> dict:
    return {
        "dataset": REBENCH,
        "task_id": "id",
        "solver": "workflow",
        "repeat_idx": 0,
        "first_grade": {"passed": True, "status": "graded"},
        "final_grade": {"passed": False, "status": "graded"},
        "final_patch": {"diff": "bad"},
        "wall_time_s": 1.0,
        "usage": {"total": 12},
        "cost": 0.1,
        "actual_api_cost": 0.1,
        "unknown_api_requests": 0,
        "status": "submitted",
    }


def test_repetitions_and_first_final_statuses(tmp_path):
    row = _episode()
    journal = tmp_path / "journal.jsonl"
    _write_rows(journal, [row])
    _write_rows(journal, [{**row, "repeat_idx": 1}])
    rows = _read_rows(journal)
    assert len({_key(r) for r in rows}) == 2
    report = summarize(rows)
    metrics = report["summary"][0]
    assert report["diagnostics"][0]["first_success"] == 1
    assert metrics["resolution_rate"] == 0
    assert metrics["patch_rate"] == 1
    assert metrics["cost_per_success"] is None


@pytest.mark.parametrize("patch", [None, {"diff": "   "}, {"diff": ""}])
def test_empty_diffs_are_not_patches(patch):
    row = {**_episode(), "final_patch": patch}
    assert summarize([row])["summary"][0]["patch_rate"] == 0


def test_combining_final_runs_requires_full_coverage_and_matching_protocol(tmp_path):
    from debugmas.report.repo_report import combine_final_runs

    manifest = json.dumps({"tasks": [{"dataset": REBENCH, "task_id": "id"}]})
    digest = hashlib.sha256(manifest.encode()).hexdigest()

    def write_run(solver, *, model="fixed", row=True):
        path = tmp_path / solver
        path.mkdir()
        (path / "manifest.json").write_text(manifest)
        config = {
            "max_attempts": 3,
            "max_steps": 30,
            "max_tokens_per_task": 300000,
            "task_timeout_s": 1800,
        }
        protocol = {
            "final": True,
            "manifest_sha256": digest,
            "repeats": 1,
            "model": model,
            "configs": [{"solver": solver, **config}],
            "commit": solver,
        }
        (path / "meta.json").write_text(json.dumps({"protocol": protocol}))
        if row:
            _write_rows(path / "journal.jsonl", [{**_episode(), "solver": solver}])
        return path

    workflow = write_run("workflow")
    agent = write_run("single_agent")
    out = tmp_path / "combined"
    combine_final_runs([workflow, agent], out)
    metrics = json.loads((out / "metrics.json").read_text())
    assert {row["solver"] for row in metrics["summary"]} == {"workflow", "single_agent"}
    assert metrics["comparisons"][0]["tasks"] == 1
    with pytest.raises(ValueError, match="already included"):
        combine_final_runs([workflow, workflow], tmp_path / "duplicate")
    with pytest.raises(ValueError, match="model or episode limits differ"):
        combine_final_runs(
            [workflow, write_run("mas_debate", model="other")], tmp_path / "mismatch"
        )
    with pytest.raises(ValueError, match="Incomplete"):
        combine_final_runs([workflow, write_run("mas_blackboard", row=False)], tmp_path / "partial")
    for path in (workflow, agent):
        data = json.loads((path / "meta.json").read_text())
        data["protocol"]["evaluation_inputs_sha256"] = hashlib.sha256(
            path.name.encode()
        ).hexdigest()
        (path / "meta.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Evaluation inputs differ"):
        combine_final_runs([workflow, agent], tmp_path / "inputs-mismatch")


def test_live_final_manifest_requires_preflight(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "split": "test",
                "tasks": [
                    {
                        "dataset": REBENCH,
                        "task_id": "unvalidated",
                        "repo": "org/subproject",
                        "language": "python",
                        "kind": "bug",
                    }
                ],
            }
        )
    )
    with pytest.raises(ValueError, match="record validation"):
        read_manifest(path, final=True)


def test_restore_frozen_artifacts_without_resolving_the_image_again(monkeypatch, tmp_path):
    from debugmas.data import repo_fetch

    task_root = tmp_path / "artifacts"
    revision = "a" * 40
    task_id = "org__subproject-1"
    relative = f"artifacts/{REBENCH}/{revision}/{task_id}"
    row = {
        "dataset": REBENCH,
        "revision": revision,
        "task_id": task_id,
        "task_dir": relative,
        "files_sha256": dict.fromkeys(ARTIFACTS, hashlib.sha256(b"fixture").hexdigest()),
        "image": f"docker.io/example/image@sha256:{'b' * 64}",
    }
    manifest = tmp_path / "frozen.json"
    manifest.write_text(json.dumps({"split": "test", "tasks": [row]}))
    urls = []

    def download(url):
        assert "huggingface.co" in url and revision in url
        urls.append(url)
        return b"fixture"

    monkeypatch.setattr(repo_fetch, "_download", download)
    repo_fetch.materialize(manifest, task_root)
    repo_fetch.materialize(manifest, task_root)
    assert len(urls) == 7
    assert (tmp_path / relative / "tests/test.sh").read_bytes() == b"fixture"
    assert json.loads(manifest.read_text())["tasks"] == [row]
    (tmp_path / relative / "instruction.md").write_text("changed")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        repo_fetch.materialize(manifest, task_root)


def test_final_solver_groups_use_the_same_frozen_tasks(monkeypatch, tmp_path):
    from argparse import ArgumentParser
    from types import SimpleNamespace

    from debugmas.experiment import repo_cli

    manifest = tmp_path / "study.json"
    manifest.write_text("{}")
    config = tmp_path / "study.yaml"
    config.write_text(
        f"repository_study:\n  manifest_sha256: {file_hash(manifest)}\n"
        "  manifest: study.json\n  tasks_per_dataset: 1\n  repeats: 1\n"
    )
    tasks = [SimpleNamespace(dataset=REBENCH)]
    calls = []
    monkeypatch.setattr(repo_cli, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(repo_cli, "read_manifest", lambda *_args, **_kwargs: tasks)

    def run(actual_tasks, path, *_args, **kwargs):
        calls.append((actual_tasks, path, kwargs["solvers"], kwargs["repeats"]))
        return tmp_path

    monkeypatch.setattr(repo_cli, "run", run)
    parser = ArgumentParser()
    parser.add_argument("--config")
    repo_cli.add_run_options(parser, final=True)
    flags = ["--config", str(config), "--live", "--run-tag", "frozen", "--max-usd", "2"]
    assert parser.parse_args(flags).solvers == repo_cli.MATRIX[:2]
    for group in (repo_cli.MATRIX[:2], repo_cli.MATRIX[2:]):
        assert (
            repo_cli.run_command(parser.parse_args([*flags, "--solvers", *group]), final=True) == 0
        )
    assert calls == [
        (tasks, manifest, repo_cli.MATRIX[:2], 1),
        (tasks, manifest, repo_cli.MATRIX[2:], 1),
    ]
    for extra in (
        ["--manifest", str(tmp_path / "other.json")],
        ["--repeats", "3"],
        ["--solvers", "mas_debate"],
    ):
        assert repo_cli.run_command(parser.parse_args([*flags, *extra]), final=True) == 2
    manifest.write_text("changed")
    assert repo_cli.run_command(parser.parse_args(flags), final=True) == 2
    assert len(calls) == 2


def test_save_validation_relocates_task_path(tmp_path):
    from debugmas.eval.repo_grader import Grade
    from debugmas.experiment.repo_cli import write_validation

    source = tmp_path / "source.json"
    final = tmp_path / "validated" / "output.json"
    source.write_text(
        json.dumps(
            {
                "split": "test",
                "tasks": [{"dataset": REBENCH, "task_id": "id", "task_dir": "original"}],
            }
        )
    )
    write_validation(
        source,
        final,
        [
            {
                "dataset": REBENCH,
                "task_id": "id",
                "validated": True,
                "empty": Grade("graded", False),
                "reference": Grade("graded", True),
            }
        ],
    )
    row = json.loads(final.read_text())["tasks"][0]
    assert row["validated"]
    assert row["task_dir"] == "../original"


def test_configured_provider_prices_feed_both_router_and_accounting():
    from debugmas.config import REPO_ROOT, Settings, load_experiment_config, resolve_llm
    from debugmas.experiment.repo_runner import _make_model

    config = load_experiment_config(REPO_ROOT / "configs/repo/dev-pilot.yaml")
    settings = Settings(_env_file=None, price_output_per_1m=99, openai_api_key="test-key")
    resolved = resolve_llm(config, settings)
    parameters = _make_model(resolved, settings)._params()
    assert parameters["extra_body"]["provider"]["allow_fallbacks"] is False
    assert (
        resolved["price_output_per_1m"]
        == parameters["extra_body"]["provider"]["max_price"]["completion"]
    )


def test_smith_unittest_reads_old_ids_and_descriptions(tmp_path):
    import subprocess
    import sys

    from debugmas.eval.repo_grader import _SMITH_UNITTEST_CHECK

    script = tmp_path / "test_demo.py"
    script.write_text(
        "import unittest\n"
        "class Unit(unittest.TestCase):\n"
        "    def test_bad(self): self.assertEqual(0, 1)\n"
        "    def test_good(self):\n"
        "        'A named regression.'\n"
        "        self.assertEqual(0, 0)\n"
        "if __name__ == '__main__': unittest.main()\n"
    )
    result = subprocess.run(
        (sys.executable, "-c", _SMITH_UNITTEST_CHECK, str(script)),
        input=json.dumps([["test_bad (__main__.Unit)"], ["A named regression."]]),
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    summary = json.loads(result.stdout.removeprefix("DEBUGMAS_GRADE "))
    assert summary == {
        "exit": 1,
        "target_passed": 0,
        "target_failed": 1,
        "regression_passed": 1,
        "observed": 2,
    }


def test_harbor_has_output_directory_before_the_verifier(monkeypatch, tmp_path):
    import subprocess

    from debugmas.data.repo_tasks import PreparedRepo
    from debugmas.eval import repo_grader
    from debugmas.sandbox.repo_docker import ContainerSpec

    class ContainerProbe:
        prepared = False

        def checked(self, *args, **kwargs):
            self.prepared = args == ("mkdir", "-p", "/tests", "/logs/verifier")

        def copy_in(self, source, destination):
            assert source == f"{tmp_path}/."
            assert destination == "/tests/"

        def read_output(self, path):
            return {"/logs/verifier/reward.txt": "1\n", "/logs/verifier/report.json": "{}"}.get(
                path
            )

    def verify(container, *_args):
        assert container.prepared
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(repo_grader, "bounded_check", verify)
    task = PreparedRepo(
        REBENCH,
        "test-one",
        "org/project",
        "revision",
        "Fix the issue.",
        ContainerSpec("local", "/workspace"),
        None,
        tmp_path,
    )
    assert repo_grader._harbor(task, ContainerProbe()) == repo_grader.Grade("graded", True, "{}")


@pytest.mark.parametrize("passes", [True, False])
def test_preflight_requires_working_public_tests(monkeypatch, tmp_path, passes):
    from types import SimpleNamespace

    from debugmas.contracts.repository import ToolResult
    from debugmas.eval import repo_grader

    reference = tmp_path / "patch"
    reference.write_text("repair")
    task = SimpleNamespace(
        dataset=REBENCH,
        task_id="test",
        tests_dir=tmp_path,
        spec=SimpleNamespace(public_tests=("pytest",)),
        reference=reference,
    )
    monkeypatch.setattr(
        repo_grader, "grade", lambda _task, diff, **kwargs: repo_grader.Grade("graded", bool(diff))
    )
    monkeypatch.setattr(
        repo_grader,
        "check_public",
        lambda _task: ToolResult(passes, "", "ok" if passes else "tests_failed"),
    )
    assert repo_grader.validate_task(task)["validated"] is passes
    task.spec.public_tests = ()
    assert not repo_grader.validate_task(task)["validated"]


def test_three_metrics_and_independent_cohort(tmp_path):
    import csv

    from debugmas.report.repo_report import save_report

    rows = [
        {**_episode(), "task_id": "old", "final_patch": None},
        {**_episode(), "task_id": "new-bad"},
        {**_episode(), "task_id": "new-fixed", "final_grade": {"status": "graded", "passed": True}},
    ]
    manifest = {
        "tasks": [
            {"dataset": REBENCH, "task_id": r["task_id"], "cohort": r["task_id"].split("-")[0]}
            for r in rows
        ]
    }
    save_report(rows, tmp_path, manifest)
    with (tmp_path / "summary.csv").open() as stream:
        summary = list(csv.DictReader(stream))[0]
    assert set(summary) == {
        "solver",
        "dataset",
        "episodes",
        "tasks",
        "resolution_rate",
        "patch_rate",
        "cost_per_success",
    }
    assert float(summary["resolution_rate"]) == pytest.approx(1 / 3)
    assert float(summary["patch_rate"]) == pytest.approx(2 / 3)
    assert float(summary["cost_per_success"]) == pytest.approx(0.3)
    with (tmp_path / "comparison.csv").open() as stream:
        [comparison] = csv.DictReader(stream)
    assert float(comparison["first_success"]) == 1
    assert float(comparison["resolution_rate"]) == pytest.approx(1 / 3)
    assert float(comparison["mean_tokens"]) == 12
    assert float(comparison["median_seconds"]) == 1
    assert float(comparison["cost_per_success"]) == pytest.approx(0.3)
    new = json.loads((tmp_path / "metrics.json").read_text())["new_tasks"][0]
    assert (new["tasks"], new["resolution_rate"], new["patch_rate"]) == (2, 0.5, 1)
    assert new["cost_per_success"] == pytest.approx(0.2)


def test_unverified_tasks_can_only_be_preflighted(tmp_path, monkeypatch):
    from debugmas.data import repo_tasks

    row = {
        "dataset": REBENCH,
        "task_id": "fresh",
        "repo": "org/project",
        "language": "python",
        "kind": "bug",
        "public_tests": ["pytest"],
    }
    manifest = tmp_path / "fresh.json"
    manifest.write_text(json.dumps({"split": "test", "tasks": [row]}))
    monkeypatch.setattr(repo_tasks, "_from_harbor", lambda row, root: row["task_id"])
    assert read_manifest(manifest, final=True, preflight=True) == ["fresh"]
    with pytest.raises(ValueError, match="record validation"):
        read_manifest(manifest, final=True)
