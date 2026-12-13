"""Lifecycle and patch events for the repository trace format."""

from __future__ import annotations

from debugmas.contracts.repository import PatchSnapshot, RepoResult
from debugmas.experiment.tracing import TaskTracer

TRACE_VERSION = 1


def submitted(tracer: TaskTracer, patch: PatchSnapshot) -> None:
    tracer.emit(
        "patch_submitted",
        agent=patch.author or None,
        step=patch.step or None,
        result={"snapshot_id": patch.snapshot_id},
    )


def finished(tracer: TaskTracer, result: RepoResult) -> None:
    tracer.emit(
        "task_end",
        result={
            "status": result.status,
            "first_snapshot_id": result.first_patch.snapshot_id if result.first_patch else None,
            "final_snapshot_id": result.final_patch.snapshot_id if result.final_patch else None,
            "submissions": len(result.candidates),
        },
        usage=result.usage.short(),
    )
