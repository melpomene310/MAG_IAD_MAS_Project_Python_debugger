"""Download a pinned published Harbor task without starting a solver."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from debugmas.data.repo_tasks import FINAL_DATASETS

PRO, REBENCH = FINAL_DATASETS
SOURCES = {
    PRO: "https://raw.githubusercontent.com/scaleapi/SWE-bench_Pro-os/{revision}/v2/tasks",
    REBENCH: "https://huggingface.co/datasets/ibragim-bad/SWE-rebench-V2.1-harbor/resolve/{revision}/tasks",
}
COMMON = ("task.toml", "instruction.md", "tests/test.sh", "tests/config.json")
ARTIFACTS = {
    PRO: (
        "tests/run_script.sh",
        "tests/parser.py",
        "tests/test_patch.patch",
        "solution/gold_patch.diff",
    ),
    REBENCH: ("tests/grade.py", "tests/test.patch", "solution/gold.patch"),
}
_GHCR_REPO = "scaleapi/swe-bench_pro-v2"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _download(url: str, headers: dict[str, str] | None = None) -> tuple[bytes, str | None]:
    with urlopen(Request(url, headers=headers or {}), timeout=45) as response:
        payload = response.read(16 * 1024 * 1024 + 1)
        if len(payload) > 16 * 1024 * 1024:
            raise ValueError(f"Published artifact exceeds 16 MiB: {url}")
        return payload, response.headers.get("Docker-Content-Digest")


def _pin_image(dataset: str, image: str) -> str:
    location, has_digest, digest = image.partition("@")
    if has_digest and _DIGEST.fullmatch(digest):
        return image
    if dataset != PRO or not image.startswith(f"ghcr.io/{_GHCR_REPO}:"):
        raise ValueError("The published task does not provide a supported Docker image reference.")
    tag = image.split(":", 1)[1]
    auth_args = urlencode({"service": "ghcr.io", "scope": f"repository:{_GHCR_REPO}:pull"})
    token_response, _ = _download("https://ghcr.io/token?" + auth_args)
    token = json.loads(token_response)["token"]
    manifest, published_digest = _download(
        f"https://ghcr.io/v2/{_GHCR_REPO}/manifests/{quote(tag, safe='')}",
        {
            "Authorization": f"Bearer {token}",
            "Accept": ",".join(
                (
                    "application/vnd.oci.image.index.v1+json",
                    "application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.docker.distribution.manifest.v2+json",
                )
            ),
        },
    )
    verified = "sha256:" + hashlib.sha256(manifest).hexdigest()
    if published_digest and published_digest != verified:
        raise ValueError("The registry's image manifest digest does not match the manifest.")
    return f"ghcr.io/{_GHCR_REPO}@{verified}"


def fetch(
    *,
    dataset: str,
    task_id: str,
    repo: str,
    revision: str,
    manifest: Path,
    task_root: Path,
    confirmed_bug: bool,
    repo_dir: str | None = None,
) -> None:
    target = _task_path(task_root, dataset, revision, task_id)
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
        raise ValueError("Use the original owner/repository identifier.")
    if manifest.exists():
        raise ValueError(f"The candidate manifest already exists: {manifest}")
    _fetch_artifacts(target, dataset, revision, task_id)
    configuration = tomllib.loads((target / "task.toml").read_text())
    meta = configuration.get("metadata", {})
    if meta.get("repo") and meta["repo"].casefold() != repo.casefold():
        raise ValueError("The requested repository does not match the published task metadata.")
    row = {
        "dataset": dataset,
        "repo": repo,
        "task_id": task_id,
        "revision": revision,
        "task_dir": os.path.relpath(target.resolve(), manifest.parent.resolve()),
        "image": _pin_image(dataset, configuration["environment"]["docker_image"]),
        "kind": "bug" if confirmed_bug else "unreviewed",
        "language": meta.get("language", "python" if confirmed_bug else "unreviewed"),
        "quality_flags": meta.get("quality_flags", []),
    }
    if repo_dir is not None:
        row["repo_dir"] = repo_dir
    manifest.parent.mkdir(parents=True, exist_ok=True)
    with manifest.open("x", encoding="utf-8") as file:
        json.dump({"split": "test", "tasks": [row]}, file, indent=2)
        file.write("\n")


def _task_path(task_root: Path, dataset: str, revision: str, task_id: str) -> Path:
    if dataset not in SOURCES:
        raise ValueError(f"Unknown published dataset: {dataset}")
    if not re.fullmatch(r"[a-z0-9_.-]+", task_id) or task_id in {".", ".."}:
        raise ValueError("Invalid benchmark task ID.")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Use an immutable 40-character source revision.")
    return task_root / dataset / revision / task_id


def _fetch_artifacts(target: Path, dataset: str, revision: str, task_id: str) -> None:
    if target.is_dir():
        return
    source = f"{SOURCES[dataset].format(revision=revision)}/{task_id}"
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="fetch-", dir=target.parent) as tmp:
        staging = Path(tmp) / task_id
        for name in (*COMMON, *ARTIFACTS[dataset]):
            out = staging / name
            out.parent.mkdir(parents=True, exist_ok=True)
            payload, _ = _download(f"{source}/{name}")
            out.write_bytes(payload)
        try:
            staging.rename(target)
        except OSError:
            if not target.is_dir():
                raise


def materialize(manifest: Path, task_root: Path) -> None:
    """Restore published artifacts at the paths recorded in a frozen manifest."""
    payload = json.loads(manifest.read_text())
    if payload["split"] != "test":
        raise ValueError("Only frozen test tasks can be downloaded here.")
    planned = []
    for row in payload["tasks"]:
        dataset, revision, task_id = row["dataset"], row["revision"], row["task_id"]
        target = _task_path(task_root, dataset, revision, task_id)
        if (manifest.parent / row["task_dir"]).resolve() != target.absolute():
            raise ValueError(f"Unexpected artifact directory for {task_id}.")
        if not _DIGEST.fullmatch(row["image"].rpartition("@")[2]):
            raise ValueError(f"Missing pinned image digest for {task_id}.")
        planned.append((target, dataset, revision, task_id))
    for entry in planned:
        _fetch_artifacts(*entry)
