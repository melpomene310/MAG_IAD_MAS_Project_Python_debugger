"""Run repository experiments and save independently graded results."""

from __future__ import annotations

import hashlib
import json
import random
import re
import subprocess
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from debugmas.config import REPO_ROOT, ExperimentConfig, Settings, model_interface_hash, resolve_llm
from debugmas.contracts.repository import RepoResult, RepoRunContext, RepoTask
from debugmas.data.repo_tasks import PreparedRepo
from debugmas.eval.repo_grader import Grade, grade
from debugmas.experiment.repo_trace import TRACE_VERSION, finished
from debugmas.experiment.tracing import EventSink, TaskTracer
from debugmas.llm.client import LLMClient
from debugmas.llm.usage import Usage
from debugmas.runtime.agent import Runtime
from debugmas.runtime.budget import Budget
from debugmas.sandbox.repo_docker import DockerFailure, DockerWorkspaces
from debugmas.solvers.repository import make_repo_solver

MATRIX = (
    "workflow",
    "single_agent",
    "mas_blackboard",
    "mas_debate",
    "mas_blackboard_no_evidence",
    "mas_debate_self_review",
)
DEBATE = ("mas_debate", "mas_debate_self_review")


def _make_model(resolved: dict[str, Any], settings: Settings) -> LLMClient:
    return LLMClient(
        model=resolved["model"],
        base_url=resolved["base_url"],
        api_key=settings.openai_api_key,
        temperature=resolved["temperature"],
        timeout_s=resolved["timeout_s"],
        max_output_tokens=resolved["max_output_tokens"],
        reasoning=resolved["reasoning"],
        provider=resolved["provider"],
        max_retries=0,
    )


def _apply_openrouter_limits(cfg: ExperimentConfig, resolved: dict[str, Any]) -> None:
    limits = cfg.llm.openrouter_limits
    if limits is None:
        return
    endpoint = urlsplit(resolved["base_url"])
    if (
        endpoint.scheme != "https"
        or endpoint.netloc != "openrouter.ai"
        or endpoint.path.rstrip("/") != "/api/v1"
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("This price-limited configuration requires https://openrouter.ai/api/v1.")
    resolved.update(
        provider={
            "order": [limits.provider],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {"prompt": limits.prompt, "completion": limits.completion, "request": 0},
        },
        price_input_per_1m=limits.prompt,
        price_cached_input_per_1m=limits.prompt,
        price_output_per_1m=limits.completion,
    )


def _solve(
    task: PreparedRepo,
    configs: list[ExperimentConfig],
    out: Path,
    repeat: int,
    model: LLMClient,
    prices: tuple[float, float, float],
    *,
    mode: str = "experiment",
) -> list[dict]:
    time_start = time.monotonic()
    first_cfg = configs[0]
    budget = Budget(first_cfg.max_tokens_per_task, first_cfg.max_steps, first_cfg.task_timeout_s)
    budget_ref = [budget]
    budgets = [budget]
    sink = EventSink(out / "trace.jsonl")

    def tracer_for(solver: str) -> TaskTracer:
        return TaskTracer(
            sink,
            out.name,
            task.task_id,
            solver,
            dataset=task.dataset,
            repeat_idx=repeat,
            trace_version=TRACE_VERSION,
            mode=mode,
        )

    def context(cfg: ExperimentConfig, current: Budget) -> RepoRunContext:
        tracer = tracer_for(cfg.solver)
        runtime = Runtime(
            model,
            current,
            tracer,
            max_output=cfg.llm.max_output_tokens or 16384,
            local_model=mode == "local_dev",
        )
        return RepoRunContext(runtime, current, tracer, cfg, repeat)

    for cfg in configs:
        tracer_for(cfg.solver).emit(
            "task_start", result={"repo": task.repo, "problem_statement": task.instruction}
        )

    results: list[RepoResult] = []
    checkpoint_id = None
    generation_usage = Usage()
    generation_unreported = 0
    generation_cost_usd = 0.0
    try:
        with DockerWorkspaces(
            task.spec, remaining_s=lambda: budget_ref[0].remaining_time_s
        ) as pool:
            workspace = pool.create()
            public = RepoTask(
                task.task_id,
                task.dataset,
                task.repo,
                task.instruction,
                workspace.list_files().output,
                task.spec.public_tests,
            )
            solvers = [make_repo_solver(cfg) for cfg in configs]
            if len(solvers) == 1:
                result = solvers[0].solve(public, workspace, context(first_cfg, budget))
                results.append(replace(result, wall_time_s=time.monotonic() - budget.started))
            else:
                try:
                    checkpoint = solvers[0].prepare_candidates(
                        public, workspace, context(first_cfg, budget)
                    )
                finally:
                    generation_usage = budget.usage
                    generation_cost_usd = budget.usd(prices)
                    generation_time = time.monotonic() - budget.started
                    generation_calls = budget.calls
                    generation_unreported = budget.unreported_tokens
                checkpoint_bytes = json.dumps(
                    checkpoint, ensure_ascii=False, sort_keys=True
                ).encode()
                checkpoint_id = hashlib.sha256(checkpoint_bytes).hexdigest()
                checkpoints = out / "checkpoints"
                checkpoints.mkdir(exist_ok=True)
                (checkpoints / f"{checkpoint_id}.json").write_bytes(checkpoint_bytes)
                tracer_for(first_cfg.solver).emit(
                    "checkpoint_saved", result={"checkpoint_id": checkpoint_id}
                )
                budgets.clear()
                for cfg, solver in zip(configs, solvers, strict=True):
                    current = Budget(cfg.max_tokens_per_task, cfg.max_steps, cfg.task_timeout_s)
                    current.started -= generation_time
                    current.calls = generation_calls
                    current.usage = generation_usage
                    current.provider_priced_usage = budget.provider_priced_usage
                    current.provider_cost_usd = budget.provider_cost_usd
                    current.unreported_tokens = generation_unreported
                    budget_ref[0] = current
                    budgets.append(current)
                    tracer_for(cfg.solver).emit(
                        "checkpoint_restored",
                        result={
                            "checkpoint_id": checkpoint_id,
                            "generation_solver": first_cfg.solver,
                        },
                    )
                    try:
                        result = solver.review_and_select(
                            json.loads(checkpoint_bytes),
                            public,
                            pool.create(),
                            context(cfg, current),
                            review_mode=cfg.solver_params["review_mode"],
                        )
                    except (DockerFailure, OSError, subprocess.TimeoutExpired) as exc:
                        result = RepoResult(task.task_id, cfg.solver, "infra_error", error=str(exc))
                    results.append(replace(result, wall_time_s=time.monotonic() - current.started))
    except (DockerFailure, OSError, subprocess.TimeoutExpired) as exc:
        by_solver = {result.solver: result for result in results}
        results = [
            by_solver.get(cfg.solver)
            or RepoResult(task.task_id, cfg.solver, "infra_error", error=str(exc))
            for cfg in configs
        ]

    grade_cache: dict[str, Grade] = {}
    rows = []
    for index, result in enumerate(results):
        current = budgets[min(index, len(budgets) - 1)]
        trace_id = f"{out.name}/{task.task_id}/{result.solver}/{repeat}"
        result = replace(
            result,
            usage=current.usage,
            trace_id=trace_id,
            wall_time_s=result.wall_time_s or time.monotonic() - time_start,
        )
        tracer = tracer_for(result.solver)
        finished(tracer, result)
        grading = {}
        for label, patch in (("first", result.first_patch), ("final", result.final_patch)):
            if result.status == "infra_error" and patch is None:
                grading[label] = Grade("infra_error", False, result.error or "")
            elif patch is None:
                grading[label] = Grade("no_patch", False)
            else:
                grading[label] = _grade_patch(task, patch.diff, grade_cache)
            tracer.emit(
                "grade_result",
                result={
                    "stage": label,
                    "snapshot_id": patch.snapshot_id if patch else None,
                    "status": grading[label].status,
                    "passed": grading[label].passed,
                },
            )
        diagnostic = (
            {
                p.snapshot_id: asdict(_grade_patch(task, p.diff, grade_cache))
                for p in result.candidates
            }
            if result.solver in DEBATE
            else {}
        )
        actual_usage = result.usage if index == 0 else result.usage - generation_usage
        cost = current.usd(prices)
        actual_cost = cost if index == 0 else max(0.0, cost - generation_cost_usd)
        rows.append(
            {
                **asdict(result),
                "dataset": task.dataset,
                "repo": task.repo,
                "repeat_idx": repeat,
                "run_tag": out.name,
                "checkpoint_id": checkpoint_id,
                "first_grade": asdict(grading["first"]),
                "final_grade": asdict(grading["final"]),
                "candidate_grades": diagnostic,
                "usage": result.usage.to_dict(),
                "cost": cost,
                "actual_api_cost": actual_cost,
                "priced_provider_calls": current.provider_priced_usage.calls,
                "unreported_tokens_bound": current.unreported_tokens,
                "unknown_api_requests": actual_usage.unknown_requests,
                "accounted_api_cost": actual_cost
                + (
                    current.unreported_tokens
                    if index == 0
                    else max(0, current.unreported_tokens - generation_unreported)
                )
                * max(prices)
                / 1e6,
            }
        )
    return rows


def _grade_patch(task: PreparedRepo, diff: str, cache: dict[str, Grade]) -> Grade:
    key = hashlib.sha256(diff.encode()).hexdigest()
    if key not in cache:
        report = grade(task, diff)
        for _ in range(2):
            if report.status != "infra_error":
                break
            report = grade(task, diff)
        cache[key] = report
    return cache[key]


def _git(*args: str) -> str:
    return subprocess.check_output(("git", *args), cwd=REPO_ROOT, text=True).strip()


def _write_rows(path: Path, items: list[dict]) -> None:
    with path.open("a", encoding="utf-8") as file:
        # A pair is a single record so resume cannot regenerate half of a shared pair.
        file.write(json.dumps(items, ensure_ascii=False) + "\n")
        file.flush()


def _read_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    with path.open() as file:
        for line in file:
            if not line.endswith("\n"):
                raise ValueError(f"Truncated results journal at {path}.")
            rows.extend(json.loads(line))
    return rows


def _key(row: dict) -> tuple:
    return row["dataset"], row["task_id"], row["solver"], row["repeat_idx"]


def _unrecorded_cost_bound(
    trace: Path, completed: set[tuple], configs: dict[str, ExperimentConfig], max_price: float
) -> float:
    if not max_price or not trace.is_file():
        return 0.0
    started = set()
    with trace.open(encoding="utf-8") as file:
        for line in file:
            if not line.endswith("\n"):
                break
            event = json.loads(line)
            if event["event"] == "task_start":
                started.add(_key(event))
    tokens = sum(configs[key[2]].max_tokens_per_task for key in started - completed)
    return tokens * max_price / 1e6


def _evaluation_inputs_hash(tasks: list[PreparedRepo]) -> str:
    digest = hashlib.sha256()
    for task in tasks:
        digest.update(json.dumps(asdict(task), sort_keys=True, default=str).encode())
        files = [p for p in (task.reference, task.spec.source_archive) if p is not None]
        if task.tests_dir is not None:
            files.extend(sorted(p for p in task.tests_dir.rglob("*") if p.is_file()))
        for path in files:
            digest.update(str(path).encode() + b"\0")
            file_digest = hashlib.sha256()
            with path.open("rb") as file:
                for block in iter(lambda: file.read(1024 * 1024), b""):
                    file_digest.update(block)
            digest.update(file_digest.digest())
    return digest.hexdigest()


def run(
    tasks: list[PreparedRepo],
    manifest: Path,
    base: ExperimentConfig,
    *,
    final: bool,
    run_tag: str,
    max_usd: float | None,
    solvers: tuple[str, ...],
    repeats: int,
    resume_from: str | None,
    local_model: str | None = None,
) -> Path:
    from debugmas.report.repo_report import save_report

    if final and _git("status", "--porcelain"):
        raise ValueError("Final runs require a clean Git worktree.")
    if local_model and final:
        raise ValueError("Local models are available for dev only.")
    if not 1 <= repeats <= 20 or (
        not local_model and (max_usd is None or not 0 < max_usd < float("inf"))
    ):
        raise ValueError("Provide positive run limits and an explicit USD ceiling.")
    if any(
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,80}", tag)
        for tag in [run_tag, *([resume_from] if resume_from else [])]
    ):
        raise ValueError("Run tags must be simple path names.")
    settings = Settings()
    configs = {name: _solver_config(base, name) for name in solvers}
    for cfg in configs.values():
        make_repo_solver(cfg)
    selected = list(configs.values())
    resolved = resolve_llm(selected[0], settings)
    if local_model:
        from debugmas.llm.ollama_local import local_client

        model, digest = local_client(local_model, resolved)
        prices = (0.0, 0.0, 0.0)
        resolved.update(
            model=local_model,
            local_model_digest=digest,
            base_url=model.base_url,
            reasoning=None,
            provider=None,
            price_input_per_1m=0.0,
            price_cached_input_per_1m=0.0,
            price_output_per_1m=0.0,
        )
    else:
        if not selected[0].llm.model:
            raise ValueError("Specify a versioned model in the repository experiment config.")
        _apply_openrouter_limits(selected[0], resolved)
        prices = tuple(
            resolved[f"price_{key}_per_1m"] for key in ("input", "cached_input", "output")
        )
        if min(prices[0], prices[2]) <= 0 or prices[1] < 0:
            raise ValueError("Set the model's input and output prices for budget enforcement.")
        model = _make_model(resolved, settings)
    manifest_bytes = manifest.read_bytes()
    metadata = {
        "commit": _git("rev-parse", "HEAD"),
        "model_interface_hash": model_interface_hash(),
        "final": final,
        "repeats": repeats,
        "tasks_per_dataset": {
            name: sum(task.dataset == name for task in tasks)
            for name in sorted({task.dataset for task in tasks})
        },
        "expected_episodes": len(tasks) * len(configs) * repeats,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "evaluation_inputs_sha256": _evaluation_inputs_hash(tasks),
        "configs": [cfg.model_dump() for cfg in selected],
        "model": resolved,
    }
    out = Path(base.results_dir) / ("final" if final else "repository_dev") / run_tag
    old_rows = []
    interrupted_cost_bound = 0.0
    if resume_from:
        previous = out.with_name(resume_from)
        old_meta = json.loads((previous / "meta.json").read_text())
        if old_meta["protocol"] != metadata:
            raise ValueError("The previous run used a different protocol.")
        old_rows = _read_rows(previous / "journal.jsonl")
        interrupted_cost_bound = old_meta.get(
            "interrupted_cost_bound", 0.0
        ) + _unrecorded_cost_bound(
            previous / "trace.jsonl", {_key(row) for row in old_rows}, configs, max(prices)
        )
    out.mkdir(parents=True, exist_ok=False)
    (out / "meta.json").write_text(
        json.dumps(
            {
                "protocol": metadata,
                "max_usd": max_usd,
                "resume_from": resume_from,
                "interrupted_cost_bound": interrupted_cost_bound,
            },
            indent=2,
        )
        + "\n"
    )
    (out / "manifest.json").write_bytes(manifest_bytes)
    frozen = json.loads(manifest_bytes)
    journal = out / "journal.jsonl"
    if old_rows:
        _write_rows(journal, old_rows)
    rows = list(old_rows)
    completed = {_key(row) for row in rows}
    spent = interrupted_cost_bound + sum(row["accounted_api_cost"] for row in rows)
    task_matrix = [(task, repeat) for task in tasks for repeat in range(repeats)]
    study = base.repository_study if final else None
    rng = random.Random(study.seed if study else 42)
    rng.shuffle(task_matrix)
    paired = all(name in configs for name in DEBATE)
    groups = [(cfg,) for name, cfg in configs.items() if not paired or name not in DEBATE]
    if paired:
        groups.append(tuple(configs[name] for name in DEBATE))
    for task, repeat in task_matrix:
        rng.shuffle(groups)
        for group in groups:
            identities = [(task.dataset, task.task_id, cfg.solver, repeat) for cfg in group]
            if all(key in completed for key in identities):
                continue
            if any(key in completed for key in identities):
                raise ValueError("An existing Debate pair is incomplete.")
            upper = sum(cfg.max_tokens_per_task for cfg in group) * max(prices) / 1e6
            if max_usd is not None and spent + upper > max_usd:
                (out / "stop_reason.txt").write_text(
                    "The next group would exceed the USD ceiling.\n"
                )
                save_report(rows, out, frozen)
                return out
            items = _solve(
                task,
                list(group),
                out,
                repeat,
                model,
                prices,
                mode="local_dev" if local_model else "experiment",
            )
            _write_rows(journal, items)
            rows.extend(items)
            completed.update(identities)
            spent += sum(row["accounted_api_cost"] for row in items)
    save_report(rows, out, frozen)
    return out


def _solver_config(base: ExperimentConfig, name: str) -> ExperimentConfig:
    from debugmas.config import load_yaml

    options = dict(base.solver_params)
    path = REPO_ROOT / "configs" / "mas" / f"{name}.yaml"
    if path.is_file():
        options.update(load_yaml(path).get("solver_params", {}))
    if name in DEBATE:
        options["review_mode"] = "self" if name.endswith("_self_review") else "cross"
    return base.model_copy(update={"solver": name, "solver_params": options})
