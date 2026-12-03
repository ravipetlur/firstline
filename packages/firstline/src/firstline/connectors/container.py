"""Runs a repo's tests in a sealed Docker or Podman container.

No network, no privileges, a read-only root, hard limits, and only the scratch tree
mounted. Firstline never pulls an image. Output is not redacted here.
"""

from __future__ import annotations

import json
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
_KILL_ATTEMPTS = 3
_KILL_GRACE_S = 10.0
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
_CHECK_WAIT_S = 30.0


class Proc(Protocol):
    def poll(self) -> int | None: ...
    def output(self) -> bytes: ...
    def output_size(self) -> int: ...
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

    def output_size(self) -> int:
        return os.fstat(self._sink.fileno()).st_size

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
        kill_grace_s: float = _KILL_GRACE_S,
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
        self._grace = kill_grace_s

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
        if stop.is_set():
            return TestRun(None, 0.0, "", stopped=True)
        if repo not in self._repos:
            return TestRun(None, 0.0, "", error="repo has no fix settings")
        if (problem := self._proxy_problem()) is not None:
            return TestRun(None, 0.0, "", error=problem)
        name = f"firstline-fix-{uuid.uuid4().hex[:12]}"
        try:
            proc = self._launch.start(self.argv(tree, repo, name))
        except OSError:
            return TestRun(None, 0.0, "", error=f"could not start {self._runtime}")
        timed_out = stopped = False
        error: str | None = None
        code: int | None = None
        while True:
            code = proc.poll()
            if code is not None:
                break
            if stop.is_set():
                stopped = True
            elif time.monotonic() - began >= timeout_s:
                timed_out = True
            elif self._size(proc) > MAX_OUTPUT_BYTES:
                error = "test output exceeded 64 MiB"
            if stopped or timed_out or error:
                if not self._stop_container(name, proc):
                    error = f"could not confirm container {name} stopped"
                code = None
                break
            stop.wait(self._poll)
        duration = time.monotonic() - began
        try:
            tail = self._decode(proc.output())
        except OSError:
            return TestRun(
                code, duration, "", timed_out=timed_out, stopped=stopped,
                error=error or "could not read test output",
            )  # fmt: skip
        return TestRun(
            exit_code=code,
            duration_s=duration,
            output_tail=tail,
            timed_out=timed_out,
            stopped=stopped,
            error=error,
        )

    @staticmethod
    def _size(proc: Proc) -> int:
        try:
            return proc.output_size()
        except OSError:
            return 0

    def _proxy_problem(self) -> str | None:
        """Docker injects `proxies` from its client config into every `docker run`."""
        if self._runtime != "docker":
            return None
        env = runtime_env()
        config_dir = env.get("DOCKER_CONFIG") or os.path.join(
            env.get("HOME") or os.path.expanduser("~"), ".docker"
        )
        try:
            data = json.loads(Path(config_dir, "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(data, dict) and data.get("proxies"):  # pyright: ignore[reportUnknownMemberType]
            return (
                "docker client config sets proxies, which would add environment variables "
                "to the test container; remove the proxies key"
            )
        return None

    def runtime_problem(self) -> str | None:
        if (problem := self._proxy_problem()) is not None:
            return problem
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

    def _stop_container(self, name: str, proc: Proc) -> bool:
        """Kill the container; true once the attached client has exited (the confirmation)."""
        commands = [[self._runtime, "kill", name]] * _KILL_ATTEMPTS
        commands.append([self._runtime, "rm", "-f", name])
        for argv in commands:
            self._run_helper(argv)
            if self._wait_exit(proc, self._grace):
                return True
        proc.kill()
        self._wait_exit(proc, _KILL_WAIT_S)
        return False

    def _run_helper(self, argv: list[str]) -> None:
        try:
            helper = self._launch.start(argv)
        except OSError:
            return
        if not self._wait_exit(helper, self._grace):
            helper.kill()
            self._wait_exit(helper, self._grace)
        try:
            helper.output()
        except OSError:
            pass

    def _wait_exit(self, proc: Proc, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(self._poll, 0.05))
        return True

    def _decode(self, data: bytes) -> str:
        text = data.decode("utf-8", errors="replace").replace("\x00", "�")
        return text[-self._max_chars :] if self._max_chars > 0 else ""
