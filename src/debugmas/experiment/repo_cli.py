"""Command handlers for repository experiments."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path

from debugmas.config import load_experiment_config
from debugmas.data import repo_fetch
from debugmas.data.repo_tasks import read_manifest, select_final
from debugmas.eval.repo_grader import validate_task
from debugmas.experiment.repo_runner import MATRIX, run


def add_run_options(parser, *, final: bool) -> None:
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--run-tag")
    parser.add_argument("--max-usd", type=float)
    parser.add_argument("--repeats", type=int, default=3 if final else 1)
    parser.add_argument("--resume-from")
    parser.add_argument("--pull-images", action="store_true")
    parser.add_argument("--validated-out", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-only", action="store_true")
    mode.add_argument("--live", action="store_true")
    if not final:
        mode.add_argument("--local-model", metavar="OLLAMA_ID")
        parser.add_argument("--config", required=True)
        parser.add_argument(
            "--solvers", nargs="+", choices=MATRIX, default=["workflow", "single_agent"]
        )


def run_command(args, *, final: bool) -> int:
    try:
        if args.validated_out is not None and not args.check_only:
            raise ValueError("--validated-out requires --check-only.")
        if args.validated_out is not None and args.validated_out.exists():
            raise ValueError("The output validation manifest already exists.")
        tasks = read_manifest(args.manifest, final=final, require_both=not args.check_only)
        if args.pull_images:
            for image in sorted({task.spec.image for task in tasks}):
                subprocess.run(("docker", "pull", image), check=True, timeout=600)
        if args.check_only:
            checks = [validate_task(task) for task in tasks]
            if args.validated_out is not None:
                write_validation(args.manifest, args.validated_out, checks)
            print(
                json.dumps(
                    checks, default=lambda obj: asdict(obj) if is_dataclass(obj) else str(obj)
                )
            )
            return 0 if all(check["validated"] for check in checks) else 1
        local_model = getattr(args, "local_model", None)
        if not args.run_tag or (not local_model and args.max_usd is None):
            raise ValueError("Provide --run-tag and specify --max-usd for a paid run.")
        if local_model and args.max_usd is not None:
            raise ValueError("Local Ollama runs do not use --max-usd.")
        out = run(
            tasks,
            args.manifest,
            load_experiment_config(args.config),
            final=final,
            run_tag=args.run_tag,
            max_usd=args.max_usd,
            solvers=MATRIX if final else tuple(dict.fromkeys(args.solvers)),
            repeats=args.repeats,
            resume_from=args.resume_from,
            local_model=local_model,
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
