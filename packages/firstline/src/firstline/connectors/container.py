"""Runs a repo's tests in a sealed Docker or Podman container.

No network, no privileges, a read-only root, hard limits, and only the scratch tree
mounted. Firstline never pulls an image. Output is not redacted here.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import IO, Literal, Protocol

from firstline.connectors.code.catalog import FixRepoSpec
from firstline.ports.tests import TestRun

# The only host variables the runtime CLI process receives.
RUNTIME_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "XDG_RUNTIME_DIR",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "CONTAINER_HOST",
    "CONTAINER_CONNECTION",
)

_POLL_INTERVAL_S = 0.5
_KILL_WAIT_S = 10.0
_CHECK_WAIT_S = 30.0


class Proc(Protocol):
    def poll(self) -> int | None: ...
    def output(self) -> bytes: ...
    def kill(self) -> None: ...


class Launcher(Protocol):
    def start(self, argv: list[str]) -> Proc: ...


def runtime_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    return {name: source[name] for name in RUNTIME_ENV_ALLOWLIST if name in source}


class _SubprocessProc:
    def __init__(self, popen: subprocess.Popen[bytes], sink: IO[bytes], tail_bytes: int) -> None:
        self._popen = popen
        self._sink = sink
        self._tail_bytes = tail_bytes

    def poll(self) -> int | None:
        return self._popen.poll()

    def output(self) -> bytes:
        self._sink.flush()
        size = os.fstat(self._sink.fileno()).st_size
        with open(self._sink.name, "rb") as fh:
            fh.seek(max(0, size - self._tail_bytes))
            data = fh.read()
        self._sink.close()
        try:
            os.unlink(self._sink.name)
        except OSError:
            pass
        return data

    def kill(self) -> None:
        if self._popen.poll() is None:
            self._popen.kill()


class SubprocessLauncher:
    """Starts the runtime CLI with an allowlisted env; output goes to a temp file."""

    def __init__(self, *, tail_bytes: int = 4 * 1024 * 1024) -> None:
        self._tail_bytes = tail_bytes

    def start(self, argv: list[str]) -> Proc:
        sink = tempfile.NamedTemporaryFile(prefix="firstline-test-", delete=False)  # noqa: SIM115
        try:
            popen = subprocess.Popen(  # noqa: S603
                argv,
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                env=runtime_env(),
                close_fds=True,
            )
        except BaseException:
            sink.close()
            os.unlink(sink.name)
            raise
        return _SubprocessProc(popen, sink, self._tail_bytes)


class ContainerTestRunner:
    def __init__(
        self,
        runtime: Literal["docker", "podman"],
        repos: Mapping[str, FixRepoSpec],
        *,
        memory: str,
        cpus: Decimal,
        pids: int,
        max_output_chars: int,
        launch: Launcher | None = None,
        poll_interval_s: float = _POLL_INTERVAL_S,
    ) -> None:
        self._runtime = runtime
        self._repos = repos
        self._memory = memory
        self._cpus = cpus
        self._pids = pids
        self._max_chars = max_output_chars
        self._launch: Launcher = (
            launch
            if launch is not None
            else SubprocessLauncher(tail_bytes=max_output_chars * 4 + 4)
        )
        self._poll = poll_interval_s

    def argv(self, tree: Path, repo: str, name: str) -> list[str]:
        spec = self._repos[repo]
        return [
            self._runtime, "run", "--rm", "--pull", "never", "--network", "none",
            "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", "65534:65534",
            "--pids-limit", str(self._pids), "--memory", self._memory,
            "--cpus", format(self._cpus, "f"),
            "-e", "HOME=/tmp", "-e", "CI=1",
            "-v", f"{tree}:/work", "-w", "/work", "--name", name,
            spec.image, *spec.test_command,
        ]  # fmt: skip

    def run(self, tree: Path, repo: str, *, timeout_s: int, stop: threading.Event) -> TestRun:
        began = time.monotonic()
        if repo not in self._repos:
            return TestRun(None, 0.0, "", error="repo has no fix settings")
        name = f"firstline-fix-{uuid.uuid4().hex[:12]}"
        try:
            proc = self._launch.start(self.argv(tree, repo, name))
        except OSError:
            return TestRun(None, 0.0, "", error=f"could not start {self._runtime}")
        timed_out = stopped = False
        code: int | None = None
        while True:
            code = proc.poll()
            if code is not None:
                break
            if stop.is_set():
                stopped = True
            elif time.monotonic() - began >= timeout_s:
                timed_out = True
            if stopped or timed_out:
                self._kill(name, proc)
                code = None
                break
            stop.wait(self._poll)
        duration = time.monotonic() - began
        return TestRun(
            exit_code=code,
            duration_s=duration,
            output_tail=self._decode(proc.output()),
            timed_out=timed_out,
            stopped=stopped,
        )

    def runtime_problem(self) -> str | None:
        code = self._check([self._runtime, "version"])
        if code is None:
            return f"{self._runtime} did not respond"
        if code != 0:
            return f"{self._runtime} is installed but not usable (is the daemon running?)"
        return None

    def missing_image(self, repo: str) -> bool:
        return self._check([self._runtime, "image", "inspect", self._repos[repo].image]) != 0

    def _check(self, argv: list[str]) -> int | None:
        try:
            proc = self._launch.start(argv)
        except OSError:
            return None
        deadline = time.monotonic() + _CHECK_WAIT_S
        while (code := proc.poll()) is None:
            if time.monotonic() >= deadline:
                proc.kill()
                return None
            time.sleep(min(self._poll, 0.1))
        proc.output()
        return code

    def _kill(self, name: str, proc: Proc) -> None:
        try:
            killer = self._launch.start([self._runtime, "kill", name])
            deadline = time.monotonic() + _KILL_WAIT_S
            while killer.poll() is None and time.monotonic() < deadline:
                time.sleep(min(self._poll, 0.05))
            killer.kill()
            killer.output()
        except OSError:
            pass
        proc.kill()
        deadline = time.monotonic() + _KILL_WAIT_S
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(min(self._poll, 0.05))

    def _decode(self, data: bytes) -> str:
        text = data.decode("utf-8", errors="replace").replace("\x00", "�")
        return text[-self._max_chars :] if self._max_chars > 0 else ""
