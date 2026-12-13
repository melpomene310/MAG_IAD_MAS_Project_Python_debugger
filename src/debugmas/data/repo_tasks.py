"""Load pinned repository tasks and keep grading inputs in a private descriptor."""

from __future__ import annotations

import hashlib
import json
import random
import tomllib
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from debugmas.sandbox.repo_docker import ContainerSpec

FINAL_DATASETS = ("swe-bench-pro-v2", "swe-rebench-v2.1")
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


def manifest_hash(manifest: Path) -> str:
    return hashlib.sha256(manifest.read_bytes()).hexdigest()


def _from_harbor(row: dict[str, Any], root: Path) -> PreparedRepo:
    task = (root / row["task_dir"]).resolve()
    config = tomllib.loads((task / "task.toml").read_text())
    env = config["environment"]
    meta = config.get("metadata", {})
    if meta.get("quality_flags"):
        raise ValueError(f"{row['task_id']} has published quality flags.")
    image = row.get("image", env["docker_image"])
    if "@sha256:" not in image:
        raise ValueError(f"Pin the image digest for {row['task_id']}.")
    repo_dir = row.get("repo_dir", env.get("workdir", "/app"))
    reference = next(
        (p for name in ("gold_patch.diff", "gold.patch") if (p := task / "solution" / name).is_file()),
        None,
    )
    cpu = min(float(row.get("cpus", env.get("cpus", 2))), 2)
    grader_timeout = min(float(config.get("verifier", {}).get("timeout_sec", 1800)), 1800)
    return PreparedRepo(
        row["dataset"], row["task_id"], row.get("repo") or meta["repo"], row["revision"],
        (task / "instruction.md").read_text(),
        ContainerSpec(
            image, repo_dir, int(row.get("memory_mb", 4096)), cpu, grader_timeout,
            tuple(row.get("public_tests", ())),
        ),
        reference, task / "tests",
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
        DEV_DATASET, row["task_id"], row["repo"], row["revision"], source["problem_statement"],
        ContainerSpec(
            image, row.get("repo_dir", "/testbed"), int(row.get("memory_mb", 4096)), 2,
            float(row.get("check_timeout_s", 180)), tuple(row.get("public_tests", ())),
            archive, source["patch"],
        ),
        ref, None, tuple(source["FAIL_TO_PASS"]), tuple(source["PASS_TO_PASS"]), unittest_script,
    )


def read_manifest(path: Path, *, final: bool, require_both: bool = True) -> list[PreparedRepo]:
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
        if final and row["dataset"] in FINAL_DATASETS:
            if require_both and row.get("validated") is not True:
                raise ValueError(f"Run the benchmark controls and record validation: {identity}.")
            if row.get("language") != "python" or row.get("kind") != "bug":
                raise ValueError(f"Only reviewed Python bug fixes are eligible: {identity}.")
            tasks.append(_from_harbor(row, path.parent))
        elif not final and row["dataset"] == DEV_DATASET:
            tasks.append(_from_smith(row, path.parent))
        else:
            raise ValueError(f"Dataset not permitted on {expected}: {row['dataset']}.")
    if not tasks or (final and require_both and {task.dataset for task in tasks} != set(FINAL_DATASETS)):
        raise ValueError(f"Missing datasets for {expected}.")
    return tasks


def select_final(
    rows: list[dict[str, Any]], *, count_per_dataset: int, dev_repos: set[str], seed: int = 42
) -> list[dict[str, Any]]:
    """Select reviewed and preflighted bugs using seeded round-robin over repositories."""
    if count_per_dataset < 1:
        raise ValueError("Select at least one task per dataset.")
    selected = []
    used_repos = {repo.casefold() for repo in dev_repos}
    used_fixes: set[str] = set()
    rng = random.Random(seed)
    for dataset in FINAL_DATASETS:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in sorted(rows, key=lambda row: row["task_id"]):
            repo = row["repo"].casefold()
            if (
                row["dataset"] == dataset and row.get("language") == "python"
                and row.get("kind") == "bug" and row.get("validated") is True
                and not row.get("quality_flags") and repo not in used_repos
            ):
                groups[repo].append(row)
        names = sorted(groups)
        rng.shuffle(names)
        for group in groups.values():
            rng.shuffle(group)
        queue = deque(names)
        count = 0
        while queue and count < count_per_dataset:
            name = queue.popleft()
            row = groups[name].pop()
            if groups[name]:
                queue.append(name)
            fix_id = row.get("fix_id", f"{name}:{row['task_id']}")
            if fix_id in used_fixes:
                continue
            used_fixes.add(fix_id)
            selected.append(row)
            used_repos.add(name)
            count += 1
        if count != count_per_dataset:
            raise ValueError(f"{dataset} has {count} eligible tasks for a target of {count_per_dataset}.")
    return selected
