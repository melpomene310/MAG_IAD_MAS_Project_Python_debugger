"""Offline baseline and MAS contract checks on an original repository fixture."""

from __future__ import annotations

import json
import tarfile
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from debugmas.config import REPO_ROOT, ExperimentConfig
from debugmas.contracts.repository import RepoResult, RepoRunContext, RepoTask
from debugmas.experiment.repo_trace import TRACE_VERSION, finished
from debugmas.experiment.tracing import EventSink, TaskTracer
from debugmas.llm.fake import FakeLLM, fake_for, load_fake_scripts
from debugmas.runtime.agent import Runtime
from debugmas.runtime.budget import Budget
from debugmas.sandbox.repo_docker import ContainerSpec, DockerWorkspaces
from debugmas.sandbox.repo_fixture import FixtureWorkspaces, patch_body
from debugmas.solvers.repository import make_repo_solver

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "repo_mini"


def _call(name: str, **args: str) -> dict:
    return {"tool_calls": [{"name": name, "arguments": args}]}


def _model(solver: str, fix: str, task_id: str) -> FakeLLM:
    if solver == "workflow":
        return FakeLLM(
            [
                _call("search", query="percentage_discount"),
                {"content": "The discount uses the unit price rather than the subtotal."},
                _call("apply_patch", diff=f"```diff\n{fix}```"),
                {"content": "Patched shop/pricing.py."},
                {"content": "ACCEPT"},
            ]
        )
    if solver in {"single_agent", "repo_example"}:
        return FakeLLM(
            [
                _call("read_file", path="shop/pricing.py"),
                _call(
                    "replace_text",
                    path="shop/pricing.py",
                    old="percentage_discount(unit_price, percent)",
                    new="percentage_discount(total, percent)",
                ),
                _call("run_public_tests"),
                _call("submit"),
                {"content": "The discount now uses the subtotal."},
            ]
        )
    path = REPO_ROOT / "tests" / "fixtures" / "mas" / f"{solver}.yaml"
    if not path.is_file():
        raise ValueError(f"Missing fixture model script: {path.relative_to(REPO_ROOT)}")
    return fake_for(load_fake_scripts(path), solver, task_id)


def smoke(
    solver: str, out_dir: Path | None = None, *, docker: bool = False
) -> tuple[RepoResult, bool]:
    task_id = "repo_mini_discount"
    task = RepoTask(
        task_id,
        "fixture",
        "debugmas/repo_mini",
        (FIXTURE / "task.md").read_text(),
        "shop/cart.py\nshop/discounts.py\nshop/pricing.py\ntests/test_cart.py",
        ("python", "-m", "pytest"),
    )
    config_path = REPO_ROOT / "configs" / "mas" / f"{solver}.yaml"
    if config_path.is_file():
        from debugmas.config import load_experiment_config

        config = load_experiment_config(config_path, {"solver": solver, "llm": {"fake": True}})
        config.llm.fake = True
    else:
        config = ExperimentConfig(solver=solver, llm={"fake": True})
    fix = (FIXTURE / "fix.diff").read_text()
    budget = Budget(config.max_tokens_per_task, config.max_steps, config.task_timeout_s)
    trace_id = f"repo_smoke_{uuid4().hex[:12]}"
    run_dir = out_dir / trace_id if out_dir is not None else None
    if run_dir is not None:
        run_dir.mkdir(parents=True)
    sink = EventSink(run_dir / "trace.jsonl" if run_dir is not None else None)
    tracer = TaskTracer(
        sink,
        trace_id,
        task_id,
        solver,
        trace_version=TRACE_VERSION,
        dataset=task.dataset,
        repeat_idx=0,
        mode="docker_smoke" if docker else "fixture_smoke",
    )
    tracer.emit(
        "task_start", result={"repo": task.repo, "problem_statement": task.problem_statement}
    )
    runtime = Runtime(_model(solver, fix, task_id), budget, tracer)
    ctx = RepoRunContext(runtime, budget, tracer, config, 0)
    if docker:
        result = _docker_smoke(task, ctx)
        passed = result.final_patch is not None
    else:
        with FixtureWorkspaces(FIXTURE / "project", fix) as fixtures:
            result = make_repo_solver(config).solve(task, fixtures.create(), ctx)
        passed = result.final_patch is not None and patch_body(
            result.final_patch.diff
        ) == patch_body(fix)
    result = replace(result, usage=budget.usage, trace_id=trace_id)
    finished(tracer, result)
    tracer.emit(
        "grade_result",
        result={
            "stage": "final",
            "status": "graded" if result.final_patch is not None else "no_patch",
            "passed": passed,
            "grader": "docker_fixture" if docker else "simulated_fixture",
        },
    )
    if run_dir is not None:
        if result.final_patch is not None:
            (run_dir / "final.patch").write_text(result.final_patch.diff, encoding="utf-8")
        row = {**asdict(result), "fixture_success": passed}
        (run_dir / "result.json").write_text(json.dumps(row, indent=2) + "\n")
    return result, passed


def _docker_smoke(task: RepoTask, ctx: RepoRunContext) -> RepoResult:
    with TemporaryDirectory(prefix="debugmas-smoke-") as directory:
        archive = Path(directory) / "project.tar.gz"
        with tarfile.open(archive, "w:gz") as source:
            source.add(FIXTURE / "project", arcname="project")
        spec = ContainerSpec(
            "debugmas:latest",
            "/debugmas-smoke",
            memory_mb=1024,
            cpus=1,
            public_tests=task.public_test_commands,
            source_archive=archive,
        )
        with DockerWorkspaces(spec, remaining_s=lambda: ctx.budget.remaining_time_s) as pool:
            workspace = pool.create()
            isolated = workspace.run_reproducer(
                "import os\n"
                "assert 'OPENAI_API_KEY' not in os.environ\n"
                "assert not os.path.exists('/var/run/docker.sock')\n"
                "assert set(os.listdir('/sys/class/net')) == {'lo'}\n"
            )
            if not isolated.ok:
                raise ValueError(f"Container isolation check failed: {isolated.output}")
            if workspace.run_public_tests().status != "tests_failed":
                raise ValueError("The original test failure was not reproduced in Docker.")
            result = make_repo_solver(ctx.config).solve(task, workspace, ctx)
            if result.final_patch is not None:
                verifier = workspace.fork("smoke_verifier")
                applied = verifier.apply_patch(result.final_patch.diff)
                passed = applied.ok and verifier.run_public_tests().ok
                if not passed:
                    raise ValueError("The final patch did not pass the clean Docker check.")
            return result
