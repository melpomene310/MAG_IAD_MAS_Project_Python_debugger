"""Export Docker smoke traces from all repository solvers for the trace viewer."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

from debugmas.experiment.repo_runner import MATRIX

FIXTURE = Path("tests/fixtures/repo_mini")


def latest_run(results: Path, solver: str) -> Path:
    for trace in sorted(
        results.glob("*/trace.jsonl"), key=lambda path: path.stat().st_mtime, reverse=True
    ):
        first = json.loads(trace.read_text(encoding="utf-8").splitlines()[0])
        if first.get("solver") == solver and first.get("mode") == "docker_smoke":
            return trace.parent
    raise ValueError(f"No repository Docker smoke for {solver} under {results}.")


def export(results: Path, output: Path) -> None:
    patch = ""
    for solver in MATRIX:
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path("results/repo_smoke"))
    parser.add_argument("--out", type=Path, default=Path("results/repository_trace_examples"))
    args = parser.parse_args()
    export(args.results, args.out)
