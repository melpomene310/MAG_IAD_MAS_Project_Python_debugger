"""Export Docker smoke traces and labeled illustrations for the trace viewer."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

FIXTURE = Path("tests/fixtures/repo_mini")
TASK_ID = "repo_mini_discount"


def latest_run(results: Path, solver: str) -> Path:
    for trace in sorted(
        results.glob("*/trace.jsonl"), key=lambda path: path.stat().st_mtime, reverse=True
    ):
        first = json.loads(trace.read_text(encoding="utf-8").splitlines()[0])
        if first.get("solver") == solver and first.get("mode") == "docker_smoke":
            return trace.parent
    raise ValueError(f"No repository Docker smoke for {solver} under {results}.")


def illustration(out: Path, solver: str, specification: list[tuple[str, str, dict]]) -> None:
    run = "illustration-" + solver
    start = datetime(2026, 12, 13, 12, tzinfo=UTC)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "trace.jsonl").open("w", encoding="utf-8") as file:
        for index, (event, agent, result) in enumerate(specification):
            row = {
                "run_id": run,
                "dataset": "fixture",
                "task_id": TASK_ID,
                "solver": solver,
                "repeat_idx": 0,
                "trace_version": 1,
                "mode": "illustration",
                "event": event,
                "agent": agent,
                "step": index,
                "result": result,
                "ts": (start + timedelta(seconds=index)).isoformat(),
            }
            file.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_illustrations(output: Path, diff: str) -> None:
    good = hashlib.sha256(diff.encode()).hexdigest()
    bad_diff = diff.replace(
        "+    return total - percentage_discount(total, percent)",
        "+    return total - percentage_discount(unit_price, 0)",
    )
    bad = hashlib.sha256(bad_diff.encode()).hexdigest()
    checkpoint = hashlib.sha256(f"{good}/{bad}".encode()).hexdigest()
    issue = {
        "repo": "debugmas/repo_mini",
        "problem_statement": (FIXTURE / "task.md").read_text(encoding="utf-8"),
    }
    complete = {"status": "submitted", "final_snapshot_id": good, "first_snapshot_id": good}
    grade = {"stage": "final", "status": "graded", "passed": True, "snapshot_id": good}
    blackboard = [
        ("task_start", "coordinator", issue),
        (
            "role_assigned",
            "coordinator",
            {"role": "investigator", "reason": "Locate discount input."},
        ),
        ("blackboard_updated", "investigator", {"finding": "The discount uses the unit price."}),
    ]
    illustration(
        output / "mas-blackboard",
        "mas_blackboard",
        [
            *blackboard,
            (
                "budget_reserve",
                "coordinator",
                {"remaining_tokens": 122000, "reserved_tokens": 120000},
            ),
            (
                "role_assigned",
                "coordinator",
                {"role": "developer", "reason": "Use the remaining repair budget."},
            ),
            ("patch_submitted", "developer", {"snapshot_id": good}),
            ("role_assigned", "coordinator", {"role": "reviewer", "snapshot_id": good}),
            ("task_end", "coordinator", complete),
            ("grade_result", "evaluator", grade),
        ],
    )
    illustration(
        output / "mas-blackboard-no-reserve",
        "mas_blackboard_no_reserve",
        [
            *blackboard,
            (
                "role_assigned",
                "coordinator",
                {"role": "reproducer", "reason": "Try a larger cart."},
            ),
            (
                "blackboard_updated",
                "reproducer",
                {"observation": "The three-unit subtotal reproduces the defect."},
            ),
            ("task_end", "coordinator", {"status": "budget_limit", "final_snapshot_id": None}),
            (
                "grade_result",
                "evaluator",
                {"stage": "final", "status": "no_patch", "passed": False},
            ),
        ],
    )
    for solver, mode in (("mas_debate", "cross"), ("mas_debate_self_review", "self")):
        cross = mode == "cross"
        subject = bad if cross else good
        shared = {"checkpoint_id": checkpoint, "generation_solver": "mas_debate"}
        start = [("task_start", "system", issue)]
        if cross:
            start += [
                ("patch_submitted", "agent_a", {"snapshot_id": good, "branch": "A"}),
                ("patch_submitted", "agent_b", {"snapshot_id": bad, "branch": "B"}),
                ("checkpoint_saved", "system", shared),
            ]
        illustration(
            output / solver.replace("_", "-"),
            solver,
            [
                *start,
                ("checkpoint_restored", "system", shared),
                ("review_started", "agent_a", {"review_mode": mode, "snapshot_id": subject}),
                (
                    "review_completed",
                    "agent_a",
                    {"review_mode": mode, "snapshot_id": subject, "finding": "Try multiple units."},
                ),
                (
                    "review_started",
                    "agent_b",
                    {"review_mode": mode, "snapshot_id": good if cross else bad},
                ),
                (
                    "review_completed",
                    "agent_b",
                    {"review_mode": mode, "snapshot_id": good if cross else bad},
                ),
                (
                    "arbiter_selected",
                    "arbiter",
                    {"snapshot_id": good, "reason": "Matches the subtotal."},
                ),
                ("task_end", "arbiter", complete),
                ("grade_result", "evaluator", grade),
            ],
        )


def export(results: Path, output: Path) -> None:
    patch = ""
    for solver in ("workflow", "single_agent"):
        run = latest_run(results, solver)
        data = json.loads((run / "result.json").read_text(encoding="utf-8"))
        if not data["fixture_success"]:
            raise ValueError(f"Docker smoke for {solver} failed.")
        target = output / solver.replace("_", "-")
        target.mkdir(parents=True, exist_ok=True)
        for name in ("trace.jsonl", "result.json", "final.patch"):
            shutil.copyfile(run / name, target / name)
        if solver == "workflow":
            patch = (run / "final.patch").read_text(encoding="utf-8")

    before, after = output / "project-before", output / "project-after"
    for target in (before, after):
        shutil.copytree(
            FIXTURE / "project",
            target,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(output.resolve())}
    subprocess.run(("git", "apply", "-"), cwd=after, env=env, input=patch, text=True, check=True)
    write_illustrations(output, patch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path("results/repo_smoke"))
    parser.add_argument("--out", type=Path, default=Path("results/repository_trace_examples"))
    args = parser.parse_args()
    export(args.results, args.out)
