import threading
from decimal import Decimal
from pathlib import Path

import pytest

from firstline.connectors.code.catalog import FixRepoSpec
from firstline.connectors.container import ContainerTestRunner


@pytest.mark.live
def test_live_container_has_no_network(tmp_path: Path) -> None:
    spec = FixRepoSpec(
        github="acme/app",
        fork="firstline-bot/app",
        image="alpine",
        test_command=("wget", "-T", "3", "-qO-", "http://example.com"),
    )
    control = FixRepoSpec(
        github="acme/app", fork="firstline-bot/app", image="alpine", test_command=("true",)
    )
    runner = ContainerTestRunner(
        "docker",
        {"app": spec, "control": control},
        memory="256m",
        cpus=Decimal(1),
        pids=64,
        max_output_chars=2000,
    )
    assert runner.runtime_problem() is None
    assert not runner.missing_image("app")
    tmp_path.chmod(0o755)
    positive = runner.run(tmp_path, "control", timeout_s=60, stop=threading.Event())
    assert positive.exit_code == 0 and positive.error is None
    result = runner.run(tmp_path, "app", timeout_s=60, stop=threading.Event())
    assert result.error is None and not result.timed_out
    assert result.exit_code is not None
    assert result.exit_code != 0
    assert result.exit_code not in {125, 126, 127}
