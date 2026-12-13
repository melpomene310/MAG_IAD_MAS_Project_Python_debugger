"""A repository workspace over a sandbox command transport."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import PurePosixPath

from debugmas.contracts.repository import PatchSnapshot, ToolResult, ToolStatus

Command = Callable[..., subprocess.CompletedProcess]
MAX_PATCH_BYTES = 512 * 1024
_PATH_COMPONENT = re.compile(r"[\x00-\x1f\x7f]")


_REPLACE_TEXT = """import json, sys
from pathlib import Path
path, old, new = json.load(sys.stdin)
target = Path(path)
if not target.is_file() or target.stat().st_size > 2 * 1024 * 1024:
    sys.exit("Expected a text file of at most 2 MiB.")
data = target.read_bytes()
try:
    data.decode("utf-8")
except UnicodeDecodeError:
    sys.exit("The file is not UTF-8 text.")
old, new = old.encode(), new.encode()
matches = data.count(old)
if matches != 1:
    sys.exit(f"Expected exactly one match, found {matches}. Read the current file first.")
target.write_bytes(data.replace(old, new, 1))
print("Text replaced.")
"""


def _unfence_patch(diff: str) -> str:
    lines = diff.strip("\n").split("\n")
    if len(lines) > 2 and lines[0].strip().lower() in {"```diff", "```patch", "```"}:
        if lines[-1].strip() == "```":
            diff = "\n".join(lines[1:-1])
    return diff if diff.endswith("\n") else diff + "\n"


def public_path(path: str) -> str:
    parsed = PurePosixPath(path)
    if (
        parsed.is_absolute()
        or any(part in {"..", ".git", ".debugmas"} for part in parsed.parts)
        or _PATH_COMPONENT.search(path)
        or "\\" in path
    ):
        raise ValueError("Expected a relative project path.")
    return parsed.as_posix()


class GitWorkspace:
    """Git commands run through the provided local fixture or Docker transport."""

    def __init__(
        self,
        run: Command,
        fork_factory: Callable[[str], GitWorkspace],
        public_tests: tuple[str, ...] = (),
        output_chars: int = 8000,
    ) -> None:
        self.run = run
        self.fork_factory = fork_factory
        self.public_tests = public_tests
        self.output_chars = output_chars

    def _checked(self, *args: str, stdin: str | None = None) -> str:
        result = self.run(*args, stdin=stdin)
        if result.returncode:
            raise ValueError(result.stderr[: self.output_chars] or "Workspace command failed.")
        return result.stdout

    def _result(self, status: ToolStatus, output: str, started: float) -> ToolResult:
        return ToolResult(
            status == "ok",
            output[: self.output_chars],
            status,
            time.monotonic() - started,
            len(output) > self.output_chars,
        )

    def _tracked(self, path: str = ".") -> list[str]:
        path = public_path(path)
        return sorted(
            set(
                self._checked(
                    "git",
                    "--literal-pathspecs",
                    "ls-files",
                    "-z",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                    "--",
                    path,
                ).split("\0")
            )
            - {""}
        )

    def list_files(self, path: str = ".") -> ToolResult:
        return self._result("ok", "\n".join(self._tracked(path)), time.monotonic())

    def search(self, query: str, path: str = ".") -> ToolResult:
        started = time.monotonic()
        path = public_path(path)
        if not query or "\n" in query or "\0" in query:
            raise ValueError("Provide a nonempty, single-line search query.")
        result = self.run(
            "git",
            "--literal-pathspecs",
            "grep",
            "--untracked",
            "-n",
            "-I",
            "-F",
            "-e",
            query,
            "--",
            path,
        )
        if result.returncode == 1:
            return self._result("ok", "", started)
        if result.returncode:
            return self._result("invalid", result.stderr, started)
        return self._result("ok", result.stdout, started)

    def _visible_file(self, path: str) -> str:
        path = public_path(path)
        if path not in self._tracked(path):
            raise ValueError("File is outside the visible project.")
        # Refuse symlinks, including symlinked parents. Git grep also avoids symlinks.
        current = PurePosixPath(path)
        for part in (current, *current.parents):
            if self.run("test", "-L", str(part)).returncode == 0:
                raise ValueError("Symbolic links cannot be read or changed.")
        return path

    def read_file(self, path: str, start: int = 1, end: int | None = None) -> ToolResult:
        started = time.monotonic()
        if start < 1 or (end is not None and end < start):
            raise ValueError("Invalid line range.")
        path = self._visible_file(path)
        last = min(end or start + 199, start + 199)
        result = self._checked("sed", "-n", f"{start},{last}p", "--", path)
        return self._result("ok", result, started)

    def replace_text(self, path: str, old: str, new: str) -> ToolResult:
        started = time.monotonic()
        if not old or len(old.encode()) + len(new.encode()) > MAX_PATCH_BYTES or "\0" in old + new:
            return self._result(
                "invalid", "Expected a nonempty match and edit within 512 KiB.", started
            )
        path = self._visible_file(path)
        result = self.run(
            "python", "-I", "-S", "-c", _REPLACE_TEXT, stdin=json.dumps([path, old, new])
        )
        return self._result(
            "invalid" if result.returncode else "ok", result.stdout + result.stderr, started
        )

    def apply_patch(self, diff: str) -> ToolResult:
        started = time.monotonic()
        if not diff.strip() or len(diff.encode()) > MAX_PATCH_BYTES or "\0" in diff:
            return self._result("invalid", "Empty or oversized patch.", started)
        result = self.run(
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "apply",
            "--recount",
            "-",
            stdin=_unfence_patch(diff),
        )
        output = "Patch applied."
        if result.returncode:
            output = result.stderr + "Use a Git unified diff or replace_text for an existing file."
        return self._result("invalid" if result.returncode else "ok", output, started)

    def _diff(self) -> str:
        # Mark new files intent-to-add so they appear in the diff. HEAD stays immutable.
        self._checked("git", "add", "--intent-to-add", "--all", "--", ".")
        return self._checked("git", "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD")

    def get_diff(self) -> ToolResult:
        return self._result("ok", self._diff(), time.monotonic())

    def run_public_tests(self, targets: list[str] | None = None) -> ToolResult:
        if not self.public_tests:
            return self._result("no_tests", "No public test command configured.", time.monotonic())
        if targets:
            for target in targets:
                path = target.split("::", 1)[0]
                if path.startswith("-") or public_path(path) != path:
                    raise ValueError("Expected a relative test file or test identifier.")
        return self._run_check(*self.public_tests, *(targets or []), is_test=True)

    def run_reproducer(self, code: str) -> ToolResult:
        if len(code.encode()) > 32768:
            raise ValueError("Reproducer exceeds 32 KiB.")
        return self._run_check("python", "-", stdin=code)

    def _run_check(self, *args: str, stdin: str | None = None, is_test: bool = False) -> ToolResult:
        started = time.monotonic()
        try:
            result = self.run(*args, stdin=stdin, check_code=True)
        except subprocess.TimeoutExpired:
            return self._result("timeout", "Check exceeded its time limit.", started)
        output = result.stdout + result.stderr
        if result.returncode == 0:
            status: ToolStatus = "ok"
        elif result.returncode == 5 and is_test:
            status = "no_tests"
        elif result.returncode in (124, 137):
            status = "timeout"
        elif result.returncode in (125, 126, 127):
            status = "infra_error"
        else:
            status = "tests_failed"
        return self._result(status, output, started)

    def submit(self) -> PatchSnapshot:
        diff = self._diff()
        if not diff.strip() or len(diff.encode()) > MAX_PATCH_BYTES:
            raise ValueError("No nonempty patch within the size limit.")
        snapshot_id = hashlib.sha256(diff.encode()).hexdigest()
        return PatchSnapshot(snapshot_id, diff, "", 0)

    def fork(self, name: str) -> GitWorkspace:
        return self.fork_factory(name)
