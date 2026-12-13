"""Restore just the seven files per SWE-rebench task in the frozen manifest."""

from __future__ import annotations

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from debugmas.data.repo_tasks import ARTIFACTS, FINAL_DATASET, verify_files

SOURCE = "https://huggingface.co/datasets/ibragim-bad/SWE-rebench-V2.1-harbor/resolve"


def _download(url: str) -> bytes:
    with urlopen(url, timeout=45) as response:
        payload = response.read(16 * 1024 * 1024 + 1)
        if len(payload) > 16 * 1024 * 1024:
            raise ValueError(f"Published artifact exceeds 16 MiB: {url}")
        return payload


def materialize(manifest: Path, task_root: Path) -> None:
    """Check all paths before downloading. Publish a task only after checking its files."""
    payload = json.loads(manifest.read_text())
    if payload["split"] != "test":
        raise ValueError("Only frozen test tasks can be downloaded here.")
    planned = []
    for row in payload["tasks"]:
        revision, task_id = row["revision"], row["task_id"]
        if row["dataset"] != FINAL_DATASET:
            raise ValueError(f"Expected {FINAL_DATASET}.")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", task_id):
            raise ValueError("Invalid benchmark task ID.")
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("Use an immutable 40-character source revision.")
        target = task_root / FINAL_DATASET / revision / task_id
        if (manifest.parent / row["task_dir"]).resolve() != target.absolute():
            raise ValueError(f"Unexpected artifact directory for {task_id}.")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", row["image"].rpartition("@")[2]):
            raise ValueError(f"Missing pinned image digest for {task_id}.")
        planned.append((target, f"{SOURCE}/{revision}/tasks/{task_id}", row["files_sha256"]))
    for target, source, hashes in planned:
        if target.is_dir():
            verify_files(target, hashes)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="fetch-", dir=target.parent) as tmp:
            staging = Path(tmp) / target.name
            for name in ARTIFACTS:
                out = staging / name
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(_download(f"{source}/{name}"))
            verify_files(staging, hashes)
            staging.rename(target)
