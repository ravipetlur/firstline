import httpx
import pytest
import pytest_socket

import firstline


def test_version() -> None:
    assert firstline.__version__ == "0.0.1"


@pytest.mark.filterwarnings("ignore:A test tried to use socket:UserWarning")
def test_network_blocked() -> None:
    with pytest.raises(pytest_socket.SocketBlockedError):
        httpx.get("http://example.com")
