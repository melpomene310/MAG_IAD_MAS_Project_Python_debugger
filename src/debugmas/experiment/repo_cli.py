"""Command handlers for repository experiments."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, is_dataclass
from pathlib import Path

from debugmas.config import REPO_ROOT, load_experiment_config
from debugmas.data import repo_fetch
from debugmas.data.repo_tasks import FINAL_DATASETS, read_manifest, select_final
from debugmas.eval.repo_grader import validate_task
from debugmas.experiment.repo_runner import DEBATE, MATRIX, run


def add_run_options(parser, *, final: bool) -> None:
    parser.add_argument("--manifest", type=Path, required=not final)
    parser.add_argument("--run-tag")
    parser.add_argument("--max-usd", type=float)
    parser.add_argument("--repeats", type=int)
    parser.add_argument("--resume-from")
    parser.add_argument("--pull-images", action="store_true")
    parser.add_argument("--pull-timeout-s", type=int, default=1800)
    parser.add_argument("--validated-out", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-only", action="store_true")
    mode.add_argument("--live", action="store_true")
    if final:
        parser.add_argument("--fetch-missing", action="store_true")
    else:
        parser.add_argument("--config", required=True)
    parser.add_argument(
        "--solvers", nargs="+", choices=MATRIX, default=MATRIX if final else MATRIX[:2]
    )


def run_command(args, *, final: bool) -> int:
    try:
        config = load_experiment_config(args.config)
        study = config.repository_study if final else None
        fixed_manifest = REPO_ROOT / study.manifest if study else None
        manifest = args.manifest or fixed_manifest
        if manifest is None:
            raise ValueError("Provide --manifest or configure repository_study.manifest.")
        repeats = args.repeats if args.repeats is not None else (study.repeats if study else 1)
        if study and args.live:
            if manifest.resolve() != fixed_manifest.resolve():
                raise ValueError("Use the manifest configured for the frozen study.")
            if repeats != study.repeats:
                raise ValueError(f"The frozen study uses {study.repeats} repeat(s).")
        if args.validated_out is not None and not args.check_only:
            raise ValueError("--validated-out requires --check-only.")
        if args.validated_out is not None and args.validated_out.exists():
            raise ValueError("The output validation manifest already exists.")
        if final and args.fetch_missing:
            if not args.check_only:
                raise ValueError("--fetch-missing requires --check-only.")
            repo_fetch.materialize(manifest, REPO_ROOT / "data" / "repo_harbor")
        tasks = read_manifest(manifest, final=final, require_both=not args.check_only)
        if study and args.live:
            if Counter(task.dataset for task in tasks) != dict.fromkeys(
                FINAL_DATASETS, study.tasks_per_dataset
            ):
                raise ValueError(
                    f"The frozen study requires {study.tasks_per_dataset} tasks per dataset."
                )
        if args.pull_images:
            if args.pull_timeout_s < 1:
                raise ValueError("The image pull timeout must be positive.")
            for image in sorted({task.spec.image for task in tasks}):
                available = subprocess.run(
                    ("docker", "image", "inspect", image), capture_output=True, timeout=30
                )
                if available.returncode:
                    subprocess.run(
                        ("docker", "pull", image), check=True, timeout=args.pull_timeout_s
                    )
        if args.check_only:
            checks = [validate_task(task) for task in tasks]
            if args.validated_out is not None:
                write_validation(manifest, args.validated_out, checks)
            print(
                json.dumps(
                    checks, default=lambda obj: asdict(obj) if is_dataclass(obj) else str(obj)
                )
            )
            return 0 if all(check["validated"] for check in checks) else 1
        if not (args.run_tag and args.max_usd is not None):
            raise ValueError("Provide --run-tag and --max-usd for a live run.")
        selected = tuple(name for name in MATRIX if name in args.solvers)
        if final and len(set(selected).intersection(DEBATE)) == 1:
            raise ValueError("Run both Debate modes together to share the initial candidates.")
        out = run(
            tasks,
            manifest,
            config,
            final=final,
            run_tag=args.run_tag,
            max_usd=args.max_usd,
            solvers=selected,
            repeats=repeats,
            resume_from=args.resume_from,
        )
        print(f"Results: {out}")
        return 2 if (out / "stop_reason.txt").exists() else 0
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        print(f"Repository experiment: {exc}", file=sys.stderr)
        return 2


def select_command(args) -> int:
    try:
        rows = json.loads(args.candidates.read_text())["tasks"]
        dev = json.loads(args.dev_manifest.read_text())
        dev_repos = {row["repo"] for row in dev["tasks"]}
        chosen = select_final(rows, count_per_dataset=args.count, dev_repos=dev_repos)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        # Input paths are relative to the original manifest.
        for row in chosen:
            row["task_dir"] = os.path.relpath(
                (args.candidates.parent / row["task_dir"]).resolve(), args.out.parent.resolve()
            )
        args.out.write_text(
            json.dumps(
                {
                    "split": "test",
                    "seed": 42,
                    "dev_repos": sorted(dev_repos),
                    "tasks": chosen,
                },
                indent=2,
            )
            + "\n"
        )
        return 0
    except (ValueError, KeyError, OSError) as exc:
        print(f"Selection failed: {exc}", file=sys.stderr)
        return 2


def write_validation(source: Path, destination: Path, checks: list[dict]) -> None:
    payload = json.loads(source.read_text())
    by_id = {(check["dataset"], check["task_id"]): check for check in checks}
    for row in payload["tasks"]:
        check = by_id[row["dataset"], row["task_id"]]
        row["validated"] = check["validated"]
        row["validation"] = {
            "empty_status": check["empty"].status,
            "empty_passed": check["empty"].passed,
            "reference_status": check["reference"].status,
            "reference_passed": check["reference"].passed,
        }
        for key in ("task_dir", "row", "archive", "reference"):
            if row.get(key):
                row[key] = os.path.relpath(
                    (source.parent / row[key]).resolve(), destination.parent.resolve()
                )
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("x", encoding="utf-8") as file:
        json.dump(payload, file, indent=2)
        file.write("\n")


def fetch_command(args) -> int:
    try:
        repo_fetch.fetch(
            dataset=args.dataset,
            task_id=args.task_id,
            repo=args.repo,
            revision=args.revision,
            manifest=args.out,
            task_root=args.task_root,
            confirmed_bug=args.python_bug,
            repo_dir=args.repo_dir,
        )
        print(f"Candidate manifest: {args.out}")
        return 0
    except (ValueError, KeyError, OSError) as exc:
        print(f"Task download failed: {exc}", file=sys.stderr)
        return 2
