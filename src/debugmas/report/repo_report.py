"""Aggregate repository episodes without collapsing repetitions or patch identities."""

from __future__ import annotations

import csv
import hashlib
import json
import random
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

from debugmas.experiment.repo_runner import MATRIX, _key, _read_rows


def paired_bootstrap(left: dict[str, float], right: dict[str, float]) -> dict:
    diff = [left[task] - right[task] for task in sorted(left.keys() & right.keys())]
    if not diff:
        return {"tasks": 0, "difference": None, "ci95": None}
    rng = random.Random(42)
    draws = sorted(mean(rng.choices(diff, k=len(diff))) for _ in range(10_000))
    return {"tasks": len(diff), "difference": mean(diff), "ci95": [draws[249], draws[9749]]}


def summarize(rows: list[dict]) -> dict:
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        groups[row["dataset"], row["solver"]].append(row)
    summary = []
    diagnostics = []
    for (dataset, solver), group in sorted(groups.items()):
        n = len(group)
        successes = sum(r["final_grade"]["passed"] for r in group)
        cost = sum(r["cost"] for r in group)
        summary.append(
            {
                "dataset": dataset,
                "solver": solver,
                "episodes": n,
                "tasks": len({r["task_id"] for r in group}),
                "resolution_rate": successes / n,
                "patch_rate": sum(
                    bool((r["final_patch"] or {}).get("diff", "").strip()) for r in group
                )
                / n,
                "cost_per_success": cost / successes if successes else None,
            }
        )
        diagnostics.append(
            {
                "dataset": dataset,
                "solver": solver,
                "first_success": sum(r["first_grade"]["passed"] for r in group) / n,
                "median_seconds": median(r["wall_time_s"] for r in group),
                "total_tokens": sum(r["usage"]["total"] for r in group),
                "model_calls": sum(
                    r["usage"].get("calls", 0) + r["usage"].get("failed_calls", 0) for r in group
                ),
                "api_errors": sum(
                    r["status"] == "llm_error" or r["usage"].get("failed_calls", 0) > 0
                    for r in group
                ),
                "failed_calls": sum(r["usage"].get("failed_calls", 0) for r in group),
                "actual_api_cost": sum(r["actual_api_cost"] for r in group),
                "accounted_api_cost": sum(
                    r.get("accounted_api_cost", r["actual_api_cost"]) for r in group
                ),
                "unknown_api_requests": sum(r["unknown_api_requests"] for r in group),
                "infra_errors": sum(r["final_grade"]["status"] == "infra_error" for r in group),
                "budget_exhaustion": sum(
                    r["status"] in {"budget_limit", "call_limit", "timeout"} for r in group
                )
                / n,
            }
        )
    comparisons = []
    pairs = ((0, 1), (2, 1), (3, 1), (2, 0), (3, 0), (2, 4), (3, 5))
    for dataset in sorted({r["dataset"] for r in rows}):
        for a_idx, b_idx in pairs:
            a, b = MATRIX[a_idx], MATRIX[b_idx]
            left = {(r["task_id"], r["repeat_idx"]): r for r in groups[dataset, a]}
            right = {(r["task_id"], r["repeat_idx"]): r for r in groups[dataset, b]}
            if not left or not right:
                continue
            a_tasks: dict[str, list[float]] = defaultdict(list)
            b_tasks: dict[str, list[float]] = defaultdict(list)
            ci_tasks: dict[str, list[float]] = defaultdict(list)
            outcomes = dict.fromkeys(("both", "left_only", "right_only", "neither"), 0)
            for key in sorted(left.keys() & right.keys()):
                x, y = left[key], right[key]
                outcome = {
                    (True, True): "both",
                    (True, False): "left_only",
                    (False, True): "right_only",
                    (False, False): "neither",
                }[x["final_grade"]["passed"], y["final_grade"]["passed"]]
                outcomes[outcome] += 1
                a_tasks[key[0]].append(float(x["final_grade"]["passed"]))
                b_tasks[key[0]].append(float(y["final_grade"]["passed"]))
                if (
                    x["final_grade"]["status"] != "infra_error"
                    and y["final_grade"]["status"] != "infra_error"
                ):
                    ci_tasks[key[0]].append(a_tasks[key[0]][-1] - b_tasks[key[0]][-1])
            comparisons.append(
                {
                    "dataset": dataset,
                    "left": a,
                    "right": b,
                    "paired_episodes": outcomes,
                    **paired_bootstrap(
                        {key: mean(x) for key, x in a_tasks.items()},
                        {key: mean(y) for key, y in b_tasks.items()},
                    ),
                    "without_infra": paired_bootstrap(
                        {k: mean(v) for k, v in ci_tasks.items()}, dict.fromkeys(ci_tasks, 0.0)
                    ),
                }
            )
    return {"summary": summary, "diagnostics": diagnostics, "comparisons": comparisons}


def save_report(rows: list[dict], out: Path, manifest: dict) -> None:
    report = summarize(rows)
    new_tasks = {
        (task["dataset"], task["task_id"])
        for task in manifest["tasks"]
        if task.get("cohort") == "new"
    }
    if new_tasks:
        new_rows = [r for r in rows if (r["dataset"], r["task_id"]) in new_tasks]
        report["new_tasks"] = summarize(new_rows)["summary"]
    (out / "metrics.json").write_text(json.dumps(report, indent=2) + "\n")
    (out / "tasks.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    )
    if report["summary"]:
        with (out / "summary.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(report["summary"][0]))
            writer.writeheader()
            writer.writerows(report["summary"])
        # Both sets of rows are built in the same loop over dataset/solver groups.
        with (out / "comparison.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                [
                    "dataset",
                    "solver",
                    "episodes",
                    "first_success",
                    "resolution_rate",
                    "median_seconds",
                    "mean_tokens",
                    "cost_per_success",
                ]
            )
            for summary, diagnostics in zip(report["summary"], report["diagnostics"], strict=True):
                writer.writerow(
                    [
                        summary["dataset"],
                        summary["solver"],
                        summary["episodes"],
                        diagnostics["first_success"],
                        summary["resolution_rate"],
                        diagnostics["median_seconds"],
                        diagnostics["total_tokens"] / summary["episodes"],
                        summary["cost_per_success"],
                    ]
                )


def combine_final_runs(runs: list[Path], out: Path) -> None:
    if not runs:
        raise ValueError("Provide at least one final run.")
    merged = {}
    reference = None
    inputs_digest = None
    origins = []
    for path in runs:
        metadata = json.loads((path / "meta.json").read_text())["protocol"]
        manifest_bytes = (path / "manifest.json").read_bytes()
        digest = hashlib.sha256(manifest_bytes).hexdigest()
        if not metadata["final"] or digest != metadata["manifest_sha256"]:
            raise ValueError(f"Invalid final manifest in {path}.")
        manifest = json.loads(manifest_bytes)
        configs = metadata["configs"]
        if current_inputs := metadata.get("evaluation_inputs_sha256"):
            if inputs_digest is not None and inputs_digest != current_inputs:
                raise ValueError(f"Evaluation inputs differ in {path}.")
            inputs_digest = current_inputs
        shared_limits = {
            tuple(
                config[key]
                for key in ("max_attempts", "max_steps", "max_tokens_per_task", "task_timeout_s")
            )
            for config in configs
        }
        signature = (digest, metadata["repeats"], metadata["model"], shared_limits)
        if len(shared_limits) != 1 or (reference is not None and signature != reference):
            raise ValueError(f"Manifest, model or episode limits differ in {path}.")
        reference = signature
        expected = {
            (task["dataset"], task["task_id"], cfg["solver"], index)
            for task in manifest["tasks"]
            for cfg in configs
            for index in range(metadata["repeats"])
        }
        rows = _read_rows(path / "journal.jsonl")
        current = {_key(row): row for row in rows}
        if len(current) != len(rows) or current.keys() != expected:
            raise ValueError(f"Incomplete or duplicated episodes in {path}.")
        if merged.keys() & current.keys():
            raise ValueError(
                f"The same configuration was already included from another run: {path}."
            )
        merged.update(current)
        origins.append({"run": str(path), "commit": metadata["commit"]})
    out.mkdir(parents=True, exist_ok=False)
    save_report(list(merged.values()), out, manifest)
    (out / "sources.json").write_text(json.dumps(origins, indent=2) + "\n")
