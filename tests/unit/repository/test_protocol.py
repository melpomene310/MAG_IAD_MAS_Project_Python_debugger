import json

import pytest

from debugmas.data.repo_tasks import read_manifest, select_final
from debugmas.experiment.repo_runner import _key, _read_rows, _write_rows
from debugmas.report.repo_report import summarize

PRO = "swe-bench-pro-v2"
REBENCH = "swe-rebench-v2.1"


def test_final_manifest_cannot_be_loaded_as_dev(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"split": "test", "tasks": []}))
    with pytest.raises(ValueError, match="only accepts dev"):
        read_manifest(path, final=False)


def test_select_validated_bugs_with_disjoint_repositories():
    template = {"language": "python", "kind": "bug", "validated": True}
    rows = [
        {**template, "dataset": dataset, "repo": repo, "task_id": task}
        for dataset, repo, task in [
            (PRO, "org/p1", "pro"),
            (PRO, "org/dev", "dev"),
            (REBENCH, "org/p1", "overlap"),
            (REBENCH, "org/p2", "rebench"),
        ]
    ]
    expected = ["pro", "rebench"]
    for candidates in (rows, list(reversed(rows))):
        selected = select_final(candidates, count_per_dataset=1, dev_repos={"org/dev"})
        assert [row["task_id"] for row in selected] == expected


def _episode() -> dict:
    return {
        "dataset": PRO,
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
    metrics = summarize(rows)["summary"][0]
    assert metrics["first_success"] == 1
    assert metrics["final_success"] == 0
    assert metrics["cost_per_success"] is None


def test_combining_final_runs_requires_full_coverage_and_matching_protocol(tmp_path):
    import hashlib

    from debugmas.report.repo_report import combine_final_runs

    manifest = json.dumps({"tasks": [{"dataset": PRO, "task_id": "id"}]})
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


def test_live_final_manifest_requires_preflight(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "split": "test",
                "tasks": [
                    {
                        "dataset": PRO,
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


def test_fetch_pinned_harbor_candidate_without_network(monkeypatch, tmp_path):
    from debugmas.data import repo_fetch

    requests = []
    digest = "a" * 64
    meta = (
        '[environment]\ndocker_image = "docker.io/test@sha256:' + digest + '"\n'
        '[metadata]\nrepo = "org/subproject"\nlanguage = "python"\n'
    )

    def download(url, headers=None):
        requests.append(url)
        return (meta if url.endswith("/task.toml") else "test fixture").encode(), None

    monkeypatch.setattr(repo_fetch, "_download", download)
    manifest = tmp_path / "candidates" / "task.json"
    repo_fetch.fetch(
        dataset=REBENCH,
        task_id="org__subproject-1",
        repo="org/subproject",
        revision="a" * 40,
        manifest=manifest,
        task_root=tmp_path / "raw",
        confirmed_bug=True,
    )
    task = read_manifest(manifest, final=True, require_both=False)[0]
    assert task.spec.image.endswith(digest)
    assert task.reference is not None
    assert len(requests) == 7
    assert all("a" * 40 in url for url in requests)


def test_restore_frozen_artifacts_without_resolving_the_image_again(monkeypatch, tmp_path):
    from debugmas.data import repo_fetch

    task_root = tmp_path / "artifacts"
    revision = "a" * 40
    task_id = "org__subproject-1"
    relative = f"artifacts/{PRO}/{revision}/{task_id}"
    row = {
        "dataset": PRO,
        "revision": revision,
        "task_id": task_id,
        "task_dir": relative,
        "image": f"ghcr.io/example/image@sha256:{'b' * 64}",
    }
    manifest = tmp_path / "frozen.json"
    manifest.write_text(json.dumps({"split": "test", "tasks": [row]}))
    urls = []

    def download(url, headers=None):
        assert "raw.githubusercontent.com" in url
        urls.append(url)
        return b"fixture", None

    monkeypatch.setattr(repo_fetch, "_download", download)
    repo_fetch.materialize(manifest, task_root)
    repo_fetch.materialize(manifest, task_root)
    assert len(urls) == 8
    assert (tmp_path / relative / "tests/test.sh").read_bytes() == b"fixture"
    assert json.loads(manifest.read_text())["tasks"] == [row]


def test_final_solver_groups_use_the_same_frozen_tasks(monkeypatch, tmp_path):
    from argparse import ArgumentParser
    from types import SimpleNamespace

    from debugmas.experiment import repo_cli

    manifest = tmp_path / "study.json"
    manifest.write_text("{}")
    config = tmp_path / "study.yaml"
    config.write_text(
        "repository_study:\n  manifest: study.json\n  tasks_per_dataset: 1\n  repeats: 1\n"
    )
    tasks = [SimpleNamespace(dataset=dataset) for dataset in (PRO, REBENCH)]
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
                "tasks": [{"dataset": PRO, "task_id": "id", "task_dir": "original"}],
            }
        )
    )
    write_validation(
        source,
        final,
        [
            {
                "dataset": PRO,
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


def test_harbor_pro_has_output_directory_before_the_verifier(monkeypatch, tmp_path):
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
            return {"/logs/verifier/reward.txt": "1\n", "/logs/verifier/output.json": "{}"}.get(
                path
            )

    def verify(container, *_args):
        assert container.prepared
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(repo_grader, "bounded_check", verify)
    task = PreparedRepo(
        PRO,
        "test-one",
        "org/project",
        "revision",
        "Fix the issue.",
        ContainerSpec("local", "/workspace"),
        None,
        tmp_path,
    )
    assert repo_grader._harbor(task, ContainerProbe()) == repo_grader.Grade("graded", True, "{}")
