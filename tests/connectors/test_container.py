import sys
import threading
from decimal import Decimal
from pathlib import Path

import pytest

from firstline.connectors.code.catalog import FixRepoSpec
from firstline.connectors.container import (
    RUNTIME_ENV_ALLOWLIST,
    ContainerTestRunner,
    SubprocessLauncher,
)
from firstline.connectors.container_fake import FakeTestRunner
from firstline.ports.tests import TestRun, TestRunner

SPEC = FixRepoSpec(
    github="acme/app",
    fork="firstline-bot/app",
    image="acme/app-tests:1",
    test_command=("pytest", "-q"),
)


class FakeProc:
    def __init__(
        self,
        polls: list[int | None],
        out: bytes = b"",
        *,
        size: int | None = None,
        output_error: bool = False,
    ) -> None:
        self._polls = polls
        self._out = out
        self._size = len(out) if size is None else size
        self._output_error = output_error
        self.killed = False
        self.dead = False
        self.reaped = False

    def poll(self) -> int | None:
        if self.killed or self.dead:
            return -9
        return self._polls.pop(0) if len(self._polls) > 1 else self._polls[0]

    def output(self) -> bytes:
        self.reaped = True
        if self._output_error:
            raise OSError("disk gone")
        return self._out

    def output_size(self) -> int:
        return self._size

    def kill(self) -> None:
        self.killed = True


class FakeLauncher:
    """First start is the main proc; later ones are helper commands (kill, rm, inspect)."""

    def __init__(
        self,
        main: FakeProc,
        *,
        dies_on: str | None = None,
        helper: FakeProc | None = None,
        helper_code: int = 0,
    ) -> None:
        self.main = main
        self.dies_on = dies_on
        self.helper = helper
        self.helper_code = helper_code
        self.helpers: list[FakeProc] = []
        self.started: list[list[str]] = []

    def start(self, argv: list[str]) -> FakeProc:
        self.started.append(argv)
        if len(self.started) == 1:
            return self.main
        if len(argv) > 1 and argv[1] == self.dies_on:
            self.main.dead = True
        if argv[1:2] == ["rm"] and self.dies_on == "rm":
            self.main.dead = True
        proc = self.helper if self.helper is not None else FakeProc([self.helper_code])
        self.helpers.append(proc)
        return proc


@pytest.fixture(autouse=True)
def _clean_docker_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path_factory.mktemp("dockercfg")))


def make(
    launcher: FakeLauncher | None = None, runtime: str = "docker", max_chars: int = 1000
) -> ContainerTestRunner:
    return ContainerTestRunner(
        runtime,  # type: ignore[arg-type]
        {"app": SPEC},
        memory="2g",
        cpus=Decimal(2),
        pids=512,
        max_output_chars=max_chars,
        launch=launcher,
        poll_interval_s=0.01,
        kill_grace_s=0.05,
    )


@pytest.mark.parametrize("runtime", ["docker", "podman"])
def test_argv_exact(runtime: str, tmp_path: Path) -> None:
    assert make(runtime=runtime).argv(tmp_path, "app", "firstline-fix-abc") == [
        runtime, "run", "--rm", "--pull", "never", "--network", "none", "--read-only",
        "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", "65534:65534", "--pids-limit", "512", "--memory", "2g", "--cpus", "2",
        "-e", "HOME=/tmp", "-e", "CI=1", "-v", f"{tmp_path}:/work", "-w", "/work",
        "--name", "firstline-fix-abc", "acme/app-tests:1", "pytest", "-q",
    ]  # fmt: skip


def test_no_env_passthrough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIRSTLINE_SECRET_X", "s3cr3t-value")
    argv = make().argv(tmp_path, "app", "n")
    assert not any("FIRSTLINE_SECRET_X" in a or "s3cr3t" in a for a in argv)
    out = _run_env_probe()
    assert "FIRSTLINE_SECRET_X" not in out


def _run_env_probe() -> list[str]:
    import json
    import time

    proc = SubprocessLauncher().start(
        [sys.executable, "-c", "import os,json;print(json.dumps(sorted(os.environ)))"]
    )
    while proc.poll() is None:
        time.sleep(0.01)
    return json.loads(proc.output().decode())


def test_runtime_env_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in RUNTIME_ENV_ALLOWLIST:
        monkeypatch.setenv(name, "v")
    monkeypatch.setenv("FIRSTLINE_SECRET_X", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("DOCKER_PASSWORD", "x")
    names = set(_run_env_probe())
    assert set(RUNTIME_ENV_ALLOWLIST) <= names
    # Python may add a few of its own (e.g. LC_CTYPE); nothing from the host beyond the list.
    host_extra = names - set(RUNTIME_ENV_ALLOWLIST) - {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert host_extra == set()


def test_allowlist_exact() -> None:
    assert RUNTIME_ENV_ALLOWLIST == (
        "PATH", "HOME", "USER", "XDG_RUNTIME_DIR", "DOCKER_HOST", "DOCKER_CONTEXT",
        "DOCKER_CONFIG", "CONTAINER_HOST", "CONTAINER_CONNECTION",
    )  # fmt: skip


def test_passing_run(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([None, 0], b"3 passed\n"))
    result = make(launcher).run(tmp_path, "app", timeout_s=5, stop=threading.Event())
    assert result.passed and result.exit_code == 0 and result.output_tail == "3 passed\n"
    assert len(launcher.started) == 1
    assert launcher.started[0][-3:] == ["acme/app-tests:1", "pytest", "-q"]


def test_failing_run(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([1], b"1 failed"))
    result = make(launcher).run(tmp_path, "app", timeout_s=5, stop=threading.Event())
    assert not result.passed and result.exit_code == 1


def test_timeout_kills_container(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([None], b"partial"))
    result = make(launcher).run(tmp_path, "app", timeout_s=0, stop=threading.Event())
    assert result.timed_out and not result.stopped and not result.passed
    name = launcher.started[0][launcher.started[0].index("--name") + 1]
    assert name.startswith("firstline-fix-") and len(name) == len("firstline-fix-") + 12
    assert ["docker", "kill", name] in launcher.started
    assert launcher.main.killed


def test_stop_event_kills_container(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([None]))
    stop = _set()
    result = make(launcher, runtime="podman").run(tmp_path, "app", timeout_s=60, stop=stop)
    assert result.stopped and not result.timed_out and not result.passed
    name = launcher.started[0][launcher.started[0].index("--name") + 1]
    assert ["podman", "kill", name] in launcher.started


def test_unknown_repo(tmp_path: Path) -> None:
    result = make(FakeLauncher(FakeProc([0]))).run(
        tmp_path, "nope", timeout_s=5, stop=threading.Event()
    )
    assert result.error and not result.passed


def test_launch_failure_is_an_error(tmp_path: Path) -> None:
    class Boom:
        def start(self, argv: list[str]) -> FakeProc:
            raise FileNotFoundError("docker")

    runner = ContainerTestRunner(
        "docker", {"app": SPEC}, memory="2g", cpus=Decimal(2), pids=512,
        max_output_chars=100, launch=Boom(),
    )  # fmt: skip
    result = runner.run(tmp_path, "app", timeout_s=5, stop=threading.Event())
    assert result.error and result.exit_code is None and not result.passed


def test_output_tail_capped_and_decoded(tmp_path: Path) -> None:
    big = b"a" * (5 * 1024 * 1024) + b"\xff\xfe bad \x00 nul \xc3(" + b"END"
    launcher = FakeLauncher(FakeProc([1], big))
    result = make(launcher, max_chars=2000).run(
        tmp_path, "app", timeout_s=5, stop=threading.Event()
    )
    assert len(result.output_tail) <= 2000
    assert result.output_tail.endswith("END")
    assert "\x00" not in result.output_tail
    assert "�" in result.output_tail


def test_subprocess_launcher_tail_of_real_file() -> None:
    import time

    proc = SubprocessLauncher(tail_bytes=100).start(
        [sys.executable, "-c", "import sys;sys.stdout.write('x'*5000+'END')"]
    )
    while proc.poll() is None:
        time.sleep(0.01)
    out = proc.output()
    assert len(out) <= 100 and out.endswith(b"END")


def test_runtime_problem_and_missing_image(tmp_path: Path) -> None:
    class Scripted:
        def __init__(self, code: int) -> None:
            self.code = code
            self.started: list[list[str]] = []

        def start(self, argv: list[str]) -> FakeProc:
            self.started.append(argv)
            return FakeProc([self.code])

    ok = Scripted(0)
    runner = ContainerTestRunner(
        "podman", {"app": SPEC}, memory="2g", cpus=Decimal(2), pids=512,
        max_output_chars=100, launch=ok,
    )  # fmt: skip
    assert runner.runtime_problem() is None
    assert runner.missing_image("app") is False
    assert ["podman", "image", "inspect", "acme/app-tests:1"] in ok.started
    bad = Scripted(1)
    runner = ContainerTestRunner(
        "docker", {"app": SPEC}, memory="2g", cpus=Decimal(2), pids=512,
        max_output_chars=100, launch=bad,
    )  # fmt: skip
    assert runner.runtime_problem()
    assert runner.missing_image("app") is True


def test_testrun_passed_and_not_collected() -> None:
    assert TestRun(0, 1.0, "").passed
    assert not TestRun(1, 1.0, "").passed
    assert not TestRun(None, 1.0, "", timed_out=True).passed
    assert not TestRun(0, 1.0, "", stopped=True).passed
    assert not TestRun(0, 1.0, "", error="x").passed
    assert TestRun.__test__ is False


def test_fake_runner_script_and_tree(tmp_path: Path) -> None:
    a, b = TestRun(1, 0.1, "red"), TestRun(0, 0.1, "green")
    fake = FakeTestRunner({"app": [a, b]})
    stop = threading.Event()
    got = [fake.run(tmp_path, "app", timeout_s=1, stop=stop) for _ in range(3)]
    assert got == [a, b, b]
    assert fake.trees == [tmp_path] * 3


def test_fake_runner_blocks_until_stopped(tmp_path: Path) -> None:
    fake = FakeTestRunner({"app": [TestRun(0, 0.0, "")]}, block_until_stopped=True)
    stop = threading.Event()
    results: list[TestRun] = []
    t = threading.Thread(
        target=lambda: results.append(fake.run(tmp_path, "app", timeout_s=30, stop=stop))
    )
    t.start()
    assert fake.started.wait(5)
    assert not results
    stop.set()
    t.join(5)
    assert results[0].stopped and not results[0].passed


def _kills(launcher: FakeLauncher) -> list[list[str]]:
    return [a for a in launcher.started if a[1:2] == ["kill"]]


def test_stop_set_before_run_does_not_launch(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([0]))
    stop = threading.Event()
    stop.set()
    result = make(launcher).run(tmp_path, "app", timeout_s=5, stop=stop)
    assert result.stopped and not result.passed
    assert launcher.started == []


def test_kill_exit_failure_retries_then_rm_then_reports_error(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([None]), helper_code=1)
    result = make(launcher).run(tmp_path, "app", timeout_s=0, stop=threading.Event())
    name = launcher.started[0][launcher.started[0].index("--name") + 1]
    assert result.timed_out
    assert result.error == f"could not confirm container {name} stopped"
    assert len(_kills(launcher)) == 3
    assert ["docker", "rm", "-f", name] in launcher.started
    assert launcher.main.killed


def test_main_ignoring_kill_reports_error(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([None]), dies_on=None)
    result = make(launcher).run(tmp_path, "app", timeout_s=60, stop=_set())
    assert result.stopped and result.error and "could not confirm" in result.error


def _set() -> threading.Event:
    """An event that becomes set shortly after the run starts."""
    e = threading.Event()
    timer = threading.Timer(0.05, e.set)
    timer.daemon = True
    timer.start()
    return e


def test_hung_killer_is_killed_and_reaped_when_client_exits(tmp_path: Path) -> None:
    hung = FakeProc([None])
    launcher = FakeLauncher(FakeProc([None]), dies_on="kill", helper=hung)
    result = make(launcher).run(tmp_path, "app", timeout_s=0, stop=threading.Event())
    assert result.timed_out and result.error is None
    assert hung.killed and hung.reaped


def test_rm_force_confirms_stop(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([None]), dies_on="rm")
    result = make(launcher).run(tmp_path, "app", timeout_s=0, stop=threading.Event())
    assert result.timed_out and result.error is None
    assert any(a[1:3] == ["rm", "-f"] for a in launcher.started)


def test_output_cap_kills_and_keeps_tail(tmp_path: Path) -> None:
    launcher = FakeLauncher(
        FakeProc([None], b"tail-data", size=64 * 1024 * 1024 + 1), dies_on="kill"
    )
    result = make(launcher).run(tmp_path, "app", timeout_s=60, stop=threading.Event())
    assert result.error == "test output exceeded 64 MiB"
    assert result.output_tail == "tail-data"
    assert not result.passed and not result.timed_out and not result.stopped
    assert len(_kills(launcher)) == 1


def test_output_read_failure_is_an_error(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakeProc([0], output_error=True))
    result = make(launcher).run(tmp_path, "app", timeout_s=5, stop=threading.Event())
    assert result.error and not result.passed and result.output_tail == ""


def _write_proxy_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "config.json").write_text(body)
    monkeypatch.setenv("DOCKER_CONFIG", str(cfg))


def test_docker_proxies_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_proxy_config(
        monkeypatch, tmp_path, '{"proxies": {"default": {"httpProxy": "http://p.example.com"}}}'
    )
    launcher = FakeLauncher(FakeProc([0]))
    runner = make(launcher)
    problem = runner.runtime_problem()
    assert problem and "proxies" in problem
    result = runner.run(tmp_path, "app", timeout_s=5, stop=threading.Event())
    assert result.error and "proxies" in result.error and not result.passed
    assert launcher.started == [["docker", "version"]] or launcher.started == []
    assert not any("run" in a[1:2] for a in launcher.started)


def test_docker_empty_proxies_and_podman_are_fine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_proxy_config(monkeypatch, tmp_path, '{"proxies": {}}')
    assert make(FakeLauncher(FakeProc([0]))).runtime_problem() is None
    _write_proxy_config_podman = tmp_path / "cfg" / "config.json"
    _write_proxy_config_podman.write_text('{"proxies": {"default": {"httpProxy": "x"}}}')
    assert make(FakeLauncher(FakeProc([0])), runtime="podman").runtime_problem() is None


def test_docker_proxies_read_from_home_when_no_docker_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DOCKER_CONFIG")
    (tmp_path / ".docker").mkdir()
    (tmp_path / ".docker" / "config.json").write_text('{"proxies": {"default": {"a": "b"}}}')
    monkeypatch.setenv("HOME", str(tmp_path))
    problem = make(FakeLauncher(FakeProc([0]))).runtime_problem()
    assert problem and "proxies" in problem


def test_runners_satisfy_the_port(tmp_path: Path) -> None:
    real: TestRunner = make(FakeLauncher(FakeProc([0])))
    fake: TestRunner = FakeTestRunner({"app": [TestRun(0, 0.0, "")]})
    assert real is not None and fake is not None
    assert TestRunner.__test__ is False  # type: ignore[attr-defined]  # pyright: ignore
