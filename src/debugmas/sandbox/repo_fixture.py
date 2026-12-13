"""Local repository fixture. No candidate code executes in this transport."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from debugmas.sandbox.repository import GitWorkspace


class FixtureWorkspaces:
    def __init__(self, source: Path, expected_diff: str) -> None:
        self.source = source
        self.expected_diff = expected_diff
        self.tmp = TemporaryDirectory(prefix="debugmas-fixture-")
        self.sequence = 0

    def __enter__(self) -> FixtureWorkspaces:
        return self

    def __exit__(self, *_: object) -> None:
        self.tmp.cleanup()

    def create(self, _name: str = "fixture") -> GitWorkspace:
        self.sequence += 1
        root = Path(self.tmp.name) / str(self.sequence)
        shutil.copytree(self.source, root)
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "GIT_AUTHOR_NAME": "DebugMAS",
            "GIT_AUTHOR_EMAIL": "debugmas@example.invalid",
            "GIT_COMMITTER_NAME": "DebugMAS",
            "GIT_COMMITTER_EMAIL": "debugmas@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }

        def run(*cmd: str, stdin: str | None = None, check_code: bool = False):
            if check_code:
                actual = work._diff()
                good = patch_body(actual) == patch_body(self.expected_diff)
                output = "Fixture: checks passed.\n" if good else "Fixture: defect reproduced.\n"
                return subprocess.CompletedProcess(cmd, 0 if good else 1, output, "")
            return subprocess.run(
                cmd,
                cwd=root,
                env=env,
                input=stdin,
                text=True,
                capture_output=True,
                timeout=10,
            )

        for args in (("init", "--quiet"), ("add", "-A"), ("commit", "--quiet", "-m", "Base")):
            result = run("git", *args)
            result.check_returncode()
        work = GitWorkspace(run, self.create, ("python", "-m", "pytest"))
        return work


def patch_body(diff: str) -> list[str]:
    return [
        line.split(" @@", 1)[0] + " @@" if line.startswith("@@ ") else line
        for line in diff.splitlines()
        if not line.startswith("index ")
    ]
