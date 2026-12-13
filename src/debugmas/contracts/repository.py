"""Public repository task and solver interfaces."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from debugmas.config import ExperimentConfig
from debugmas.experiment.tracing import TaskTracer
from debugmas.llm.usage import Usage

ToolStatus = Literal["ok", "tests_failed", "no_tests", "invalid", "timeout", "infra_error"]


@dataclass(frozen=True)
class RepoTask:
    task_id: str
    dataset: str
    repo: str
    problem_statement: str
    tree_summary: str
    public_test_commands: tuple[str, ...]


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    output: str
    status: ToolStatus
    elapsed_s: float = 0.0
    truncated: bool = False


@dataclass(frozen=True)
class PatchSnapshot:
    snapshot_id: str
    diff: str
    author: str
    step: int


class RepoWorkspace(Protocol):
    def list_files(self, path: str = ".") -> ToolResult: ...

    def search(self, query: str, path: str = ".") -> ToolResult: ...

    def read_file(self, path: str, start: int = 1, end: int | None = None) -> ToolResult: ...

    def replace_text(self, path: str, old: str, new: str) -> ToolResult: ...

    def apply_patch(self, diff: str) -> ToolResult: ...

    def get_diff(self) -> ToolResult: ...

    def run_public_tests(self, targets: list[str] | None = None) -> ToolResult: ...

    def run_reproducer(self, code: str) -> ToolResult: ...

    def submit(self) -> PatchSnapshot: ...

    def fork(self, name: str) -> RepoWorkspace: ...


class EpisodeBudget(Protocol):
    @property
    def remaining_tokens(self) -> int: ...

    @property
    def remaining_calls(self) -> int: ...

    @property
    def remaining_time_s(self) -> float: ...

    @property
    def remaining_token_fraction(self) -> float: ...

    def exhausted(self) -> bool: ...


@dataclass
class AgentResponse:
    content: str
    history: list[dict[str, Any]]
    usage: Usage
    status: str
    submissions: tuple[PatchSnapshot, ...] = ()
    recovered_snapshot_id: str | None = None


class AgentRuntime(Protocol):
    def run(
        self,
        *,
        role: str,
        prompt: str,
        instruction: str,
        workspace: RepoWorkspace,
        tools: tuple[str, ...],
        max_calls: int,
        token_limit: int | None = None,
        time_limit_s: float | None = None,
        history: list[dict[str, Any]] | None = None,
        edit_window: int = 0,
    ) -> AgentResponse: ...


@dataclass
class RepoRunContext:
    runtime: AgentRuntime
    budget: EpisodeBudget
    tracer: TaskTracer
    config: ExperimentConfig
    repeat_idx: int


@dataclass
class RepoResult:
    task_id: str
    solver: str
    status: str
    first_patch: PatchSnapshot | None = None
    final_patch: PatchSnapshot | None = None
    candidates: list[PatchSnapshot] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    wall_time_s: float = 0.0
    trace_id: str = ""
    error: str | None = None


class RepoSolver(Protocol):
    def solve(
        self, task: RepoTask, workspace: RepoWorkspace, ctx: RepoRunContext
    ) -> RepoResult: ...


class PairedDebateSolver(RepoSolver, Protocol):
    def prepare_candidates(
        self,
        task: RepoTask,
        workspace: RepoWorkspace,
        ctx: RepoRunContext,
    ) -> dict[str, Any]: ...

    def review_and_select(
        self,
        checkpoint: dict[str, Any],
        task: RepoTask,
        workspace: RepoWorkspace,
        ctx: RepoRunContext,
        *,
        review_mode: Literal["cross", "self"],
    ) -> RepoResult: ...
