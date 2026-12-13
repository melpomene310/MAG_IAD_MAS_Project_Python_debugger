"""Docker isolation for repository workspaces and independent grading."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from debugmas.sandbox.repository import GitWorkspace


class DockerFailure(RuntimeError):
    """The container or its initial state could not be prepared."""


@dataclass(frozen=True)
class ContainerSpec:
    image: str
    repo_dir: str
    memory_mb: int = 4096
    cpus: float = 2
    check_timeout_s: float = 180
    public_tests: tuple[str, ...] = ()
    source_archive: Path | None = None
    initial_patch: str = ""
    conda_env: str | None = None

    def __post_init__(self) -> None:
        path = PurePosixPath(self.repo_dir)
        if not path.is_absolute() or path == PurePosixPath("/") or ".." in path.parts:
            raise ValueError("The container repository directory must be absolute and non-root.")


def _docker(
    *args: str, stdin: str | None = None, timeout: float = 60
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ("docker", *args),
        input=stdin,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )


@dataclass
class Container:
    name: str
    spec: ContainerSpec

    def execute(
        self, *args: str, stdin: str | None = None, timeout: float = 30, repo: bool = True
    ) -> subprocess.CompletedProcess:
        workdir = self.spec.repo_dir if repo else "/"
        command = ["exec", "-i", "--workdir", workdir]
        command.extend(("--env", "GIT_CONFIG_NOSYSTEM=1", "--env", "GIT_CONFIG_GLOBAL=/dev/null"))
        command.extend(("--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "GIT_OPTIONAL_LOCKS=0"))
        return _docker(*command, self.name, *args, stdin=stdin, timeout=timeout)

    def checked(self, *args: str, **kwargs) -> str:
        result = self.execute(*args, **kwargs)
        if result.returncode:
            raise DockerFailure(
                f"Container command failed ({result.returncode}): {result.stderr[-3000:]}"
            )
        return result.stdout

    def copy_in(self, source: str | Path, destination: str) -> None:
        result = _docker("cp", str(source), f"{self.name}:{destination}", timeout=180)
        if result.returncode:
            raise DockerFailure(result.stderr[-3000:])

    def read_output(self, path: str) -> str | None:
        result = self.execute("head", "-c", "1000000", "--", path, repo=False)
        return result.stdout if result.returncode == 0 else None


class Containers:
    def __init__(self, spec: ContainerSpec) -> None:
        self.spec = spec
        self.names: list[str] = []

    def __enter__(self) -> Containers:
        return self

    def __exit__(self, *_: object) -> None:
        for name in reversed(self.names):
            _docker("rm", "-f", name, timeout=20)

    def start(self) -> Container:
        spec = self.spec
        created = _docker(
            "create",
            "--pull=never",
            "--network=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=256",
            f"--memory={spec.memory_mb}m",
            f"--cpus={spec.cpus}",
            "--entrypoint=/bin/sh",
            spec.image,
            "-c",
            "exec sleep infinity",
        )
        if created.returncode:
            raise DockerFailure(created.stderr[-3000:])
        name = created.stdout.strip()
        self.names.append(name)
        started = _docker("start", name)
        if started.returncode:
            self.close(name)
            raise DockerFailure(started.stderr[-3000:])
        return Container(name, spec)

    def close(self, name: str) -> None:
        _docker("rm", "-f", name, timeout=20)
        self.names.remove(name)

    @contextmanager
    def temporary(self) -> Iterator[Container]:
        container = self.start()
        try:
            yield container
        finally:
            self.close(container.name)

    def prepare(
        self, container: Container, *, archive: Path | None = None, clean_git: bool
    ) -> None:
        if archive is not None:
            container.checked("mkdir", "-p", self.spec.repo_dir, repo=False)
            container.copy_in(archive, "/tmp/debugmas-source.tar.gz")
            container.checked(
                "tar",
                "-xzf",
                "/tmp/debugmas-source.tar.gz",
                "--strip-components=1",
                "--no-same-owner",
                "--no-same-permissions",
            )
            container.checked("rm", "-f", "/tmp/debugmas-source.tar.gz")
        if clean_git:
            container.checked("rm", "-rf", "--", ".git")
            container.checked("git", "init", "-q")
        if self.spec.initial_patch:
            already_buggy = container.execute(
                "git", "apply", "-R", "--check", "-", stdin=self.spec.initial_patch
            )
            if already_buggy.returncode:
                container.checked("git", "apply", "-", stdin=self.spec.initial_patch)
        if clean_git:
            container.checked("git", "add", "-A", timeout=90)
            container.checked(
                "git",
                "-c",
                "user.name=DebugMAS",
                "-c",
                "user.email=debugmas@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "-qm",
                "Initial state",
                timeout=90,
            )


class DockerWorkspaces(Containers):
    def __init__(
        self, spec: ContainerSpec, *, remaining_s: Callable[[], float], output_chars: int = 8000
    ) -> None:
        super().__init__(spec)
        self.remaining_s = remaining_s
        self.output_chars = output_chars

    def create(self, _name: str = "workspace") -> GitWorkspace:
        container = self.start()
        self.prepare(container, archive=self.spec.source_archive, clean_git=True)

        def run(*cmd: str, stdin: str | None = None, check_code: bool = False):
            remaining = self.remaining_s()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, 0)
            if not check_code:
                return container.execute(*cmd, stdin=stdin, timeout=min(remaining, 30))
            snapshot = workspace._diff()
            with self.temporary() as disposable:
                self.prepare(disposable, archive=self.spec.source_archive, clean_git=True)
                if snapshot:
                    disposable.checked("git", "apply", "-", stdin=snapshot)
                return bounded_check(
                    disposable, cmd, stdin, min(self.remaining_s(), self.spec.check_timeout_s)
                )

        workspace = GitWorkspace(run, self.create, self.spec.public_tests, self.output_chars)
        return workspace


def bounded_check(
    container: Container, cmd: tuple[str, ...], stdin: str | None, timeout: float
) -> subprocess.CompletedProcess:
    if timeout <= 0:
        raise subprocess.TimeoutExpired(cmd, timeout)
    if container.spec.conda_env:
        cmd = (
            "bash",
            "-c",
            'source /opt/miniconda3/bin/activate "$1" && shift && exec "$@"',
            "debugmas-conda",
            container.spec.conda_env,
            *cmd,
        )
    # Keep command output bounded inside the sandbox and retain the original exit status.
    wrapper = (
        'out=$(mktemp); (ulimit -f 2048; "$@") >"$out" 2>&1; '
        'code=$?; tail -c 12000 "$out"; exit "$code"'
    )
    return container.execute(
        "/bin/sh", "-c", wrapper, "debugmas-check", *cmd, stdin=stdin, timeout=timeout
    )
