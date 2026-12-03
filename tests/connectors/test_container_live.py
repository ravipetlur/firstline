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
    runner = ContainerTestRunner(
        "docker", {"app": spec}, memory="256m", cpus=Decimal(1), pids=64, max_output_chars=2000
    )
    assert runner.runtime_problem() is None
    result = runner.run(tmp_path, "app", timeout_s=30, stop=threading.Event())
    assert result.exit_code not in (0, None)
