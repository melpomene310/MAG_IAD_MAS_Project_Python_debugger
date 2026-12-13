"""Load pinned repository tasks and keep grading inputs in a private descriptor."""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from debugmas.sandbox.repo_docker import ContainerSpec

FINAL_DATASET = "swe-rebench-v2.1"
ARTIFACTS = (
    "task.toml",
    "instruction.md",
    "tests/test.sh",
    "tests/config.json",
    "tests/grade.py",
    "tests/test.patch",
    "solution/gold.patch",
)
CONTROLS = {
    "empty_status": "graded",
    "empty_passed": False,
    "reference_status": "graded",
    "reference_passed": True,
    "public_status": "ok",
}
DEV_DATASET = "swe-smith"


@dataclass(frozen=True)
class PreparedRepo:
    dataset: str
    task_id: str
    repo: str
    revision: str
    instruction: str
    spec: ContainerSpec
    reference: Path | None
    tests_dir: Path | None
    fail_to_pass: tuple[str, ...] = ()
    pass_to_pass: tuple[str, ...] = ()
    unittest_script: str | None = None


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_files(task: Path, hashes: dict[str, str]) -> None:
    if set(hashes) != set(ARTIFACTS):
        raise ValueError(f"Missing checksums for {task.name}.")
    for name in ARTIFACTS:
        if file_hash(task / name) != hashes[name]:
            raise ValueError(f"Checksum mismatch: {task.name}/{name}")


def _from_harbor(row: dict[str, Any], root: Path) -> PreparedRepo:
    task = (root / row["task_dir"]).resolve()
    verify_files(task, row["files_sha256"])
    config = tomllib.loads((task / "task.toml").read_text())
    env = config["environment"]
    meta = config.get("metadata", {})
    if meta.get("quality_flags"):
        raise ValueError(f"{row['task_id']} has published quality flags.")
    image = row.get("image", env["docker_image"])
    if "@sha256:" not in image:
        raise ValueError(f"Pin the image digest for {row['task_id']}.")
    repo_dir = row.get("repo_dir", env.get("workdir", "/app"))
    reference = task / "solution/gold.patch"
    cpu = min(float(row.get("cpus", env.get("cpus", 2))), 2)
    grader_timeout = min(float(config.get("verifier", {}).get("timeout_sec", 1800)), 1800)
    return PreparedRepo(
        row["dataset"],
        row["task_id"],
        row.get("repo") or meta["repo"],
        row["revision"],
        (task / "instruction.md").read_text(),
        ContainerSpec(
            image,
            repo_dir,
            int(row.get("memory_mb", 4096)),
            cpu,
            grader_timeout,
            tuple(row.get("public_tests", ())),
        ),
        reference,
        task / "tests",
    )


def _from_smith(row: dict[str, Any], root: Path) -> PreparedRepo:
    source = json.loads((root / row["row"]).read_text())
    if source["instance_id"] != row["task_id"]:
        raise ValueError(f"SWE-smith instance ID mismatch: {row['task_id']}.")
    if row.get("archive") and not row.get("repo_dir"):
        raise ValueError("An archive requires an explicit repository directory.")
    archive = (root / row["archive"]).resolve() if row.get("archive") else None
    ref = (root / row["reference"]).resolve() if row.get("reference") else None
    image = row.get("image", source["image_name"])
    unittest_script = row.get("unittest_script")
    if unittest_script is not None:
        script = PurePosixPath(unittest_script)
        if script.is_absolute() or ".." in script.parts or script.suffix != ".py":
            raise ValueError("unittest_script must be a relative Python file.")
    return PreparedRepo(
        DEV_DATASET,
        row["task_id"],
        row["repo"],
        row["revision"],
        source["problem_statement"],
        ContainerSpec(
            image,
            row.get("repo_dir", "/testbed"),
            int(row.get("memory_mb", 4096)),
            2,
            float(row.get("check_timeout_s", 180)),
            tuple(row.get("public_tests", ())),
            archive,
            source["patch"],
            conda_env=row.get("conda_env", None if archive else "testbed"),
        ),
        ref,
        None,
        tuple(source["FAIL_TO_PASS"]),
        tuple(source["PASS_TO_PASS"]),
        unittest_script,
    )


def read_manifest(path: Path, *, final: bool, preflight: bool = False) -> list[PreparedRepo]:
    payload = json.loads(path.read_text())
    expected = "test" if final else "dev"
    if payload["split"] != expected:
        raise ValueError(f"This command only accepts {expected} manifests.")
    tasks = []
    seen = set()
    repositories = {repo.casefold(): "dev" for repo in payload.get("dev_repos", [])}
    for row in payload["tasks"]:
        repo = row["repo"].casefold()
        identity = row["dataset"], row["task_id"]
        if identity in seen or repositories.setdefault(repo, row["dataset"]) != row["dataset"]:
            raise ValueError(f"Duplicate task or repository overlap: {identity}.")
        seen.add(identity)
        if final and row["dataset"] == FINAL_DATASET:
            if not preflight and (
                row.get("validated") is not True or row.get("validation") != CONTROLS
            ):
                raise ValueError(f"Run the benchmark controls and record validation: {identity}.")
            if not row.get("public_tests") or row.get("quality_flags"):
                raise ValueError(f"Require public checks and no quality flags: {identity}.")
            if row.get("language") != "python" or row.get("kind") != "bug":
                raise ValueError(f"Only reviewed Python bug fixes are eligible: {identity}.")
            tasks.append(_from_harbor(row, path.parent))
        elif not final and row["dataset"] == DEV_DATASET:
            tasks.append(_from_smith(row, path.parent))
        else:
            raise ValueError(f"Dataset not permitted on {expected}: {row['dataset']}.")
    if not tasks:
        raise ValueError(f"Missing datasets for {expected}.")
    return tasks
