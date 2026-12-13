"""Contract checks for the official verifier transport."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from debugmas.data.repo_tasks import _from_smith
from debugmas.eval.repo_grader import _harbor
from debugmas.sandbox.repo_docker import ContainerSpec, bounded_check


def test_harbor_creates_verifier_output_directory_before_running_tests():
    container = Mock()
    container.spec = ContainerSpec("harbor", "/app")
    container.execute.return_value = subprocess.CompletedProcess("tests", 0, "pass", "")
    container.read_output.side_effect = ("1\n", '{"tests": []}')
    task = SimpleNamespace(
        dataset="swe-rebench-v2.1", tests_dir=Path("/fixture/tests"), spec=container.spec
    )

    result = _harbor(task, container)

    container.checked.assert_called_once_with("mkdir", "-p", "/tests", "/logs/verifier", repo=False)
    assert container.method_calls[0][0] == "checked"
    assert result.status == "graded" and result.passed


def test_smith_activates_conda_before_running_the_check():
    container = Mock()
    container.spec = ContainerSpec("swe-smith", "/testbed", conda_env="testbed")
    bounded_check(container, ("python", "-c", "print('ok')"), "input", 9)

    args, kwargs = container.execute.call_args
    assert args[-4:] == ("testbed", "python", "-c", "print('ok')")
    assert 'source /opt/miniconda3/bin/activate "$1"' in args[-6]
    assert kwargs == {"stdin": "input", "timeout": 9}


def test_archive_based_dev_fixture_keeps_its_python_without_conda(tmp_path):
    source = {
        "instance_id": "id",
        "image_name": "fixture",
        "problem_statement": "Fix the problem.",
        "patch": "",
        "FAIL_TO_PASS": [],
        "PASS_TO_PASS": [],
    }
    (tmp_path / "source.json").write_text(json.dumps(source))
    row = {"row": "source.json", "task_id": "id", "repo": "org/example", "revision": "rev"}
    assert _from_smith(row, tmp_path).spec.conda_env == "testbed"
    archive = dict(row, archive="source.tar.gz", repo_dir="/workspace")
    assert _from_smith(archive, tmp_path).spec.conda_env is None
    assert _from_smith(dict(archive, conda_env="custom"), tmp_path).spec.conda_env == "custom"
