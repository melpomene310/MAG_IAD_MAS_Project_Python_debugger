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


def test_repetitions_and_first_final_statuses(tmp_path):
    row = {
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
    journal = tmp_path / "journal.jsonl"
    _write_rows(journal, [row])
    _write_rows(journal, [{**row, "repeat_idx": 1}])
    rows = _read_rows(journal)
    assert len({_key(r) for r in rows}) == 2
    metrics = summarize(rows)["summary"][0]
    assert metrics["first_success"] == 1
    assert metrics["final_success"] == 0
    assert metrics["cost_per_success"] is None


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
