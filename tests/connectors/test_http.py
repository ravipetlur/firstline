import httpx
import pytest
import respx

from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.http import (
    NotFoundError,
    RateLimitedError,
    WriteAttemptError,
    read_only_client,
    write_client,
)

BASE = "https://example-support.atlassian.net"
AUTH = httpx.BasicAuth("agent@acme.example", "synthetic-token")
ALLOWED = frozenset({"/rest/api/3/search/jql"})


@pytest.fixture
def router():
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        yield r


def test_read_only_allows_get_and_allowlisted_post(router: respx.MockRouter) -> None:
    router.get("/rest/api/3/myself").respond(200, json={})
    router.post("/rest/api/3/search/jql").respond(200, json={"issues": []})
    with read_only_client(BASE, AUTH, allowed_post_paths=ALLOWED) as c:
        assert c.get("/rest/api/3/myself").status_code == 200
        assert c.post("/rest/api/3/search/jql", json={}).status_code == 200


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_read_only_blocks_writes_before_sending(method: str, router: respx.MockRouter) -> None:
    route = router.route().respond(200)
    with read_only_client(BASE, AUTH, allowed_post_paths=ALLOWED) as c:
        with pytest.raises(WriteAttemptError):
            c.request(method, "/rest/api/3/issue/ACME-1/comment", json={})
        with pytest.raises(WriteAttemptError):
            c.put("/rest/api/3/search/jql", json={})
    assert not route.called


def test_write_client_can_post(router: respx.MockRouter) -> None:
    router.post("/rest/api/3/issue/ACME-1/comment").respond(201, json={"id": "1"})
    with write_client(BASE, AUTH) as c:
        assert c.post("/rest/api/3/issue/ACME-1/comment", json={}).status_code == 201


@pytest.mark.parametrize("factory", ["ro", "rw"])
def test_429_is_retryable_with_retry_after(factory: str, router: respx.MockRouter) -> None:
    router.get("/x").respond(429, headers={"Retry-After": "7"})
    c = (
        read_only_client(BASE, AUTH, allowed_post_paths=ALLOWED)
        if factory == "ro"
        else write_client(BASE, AUTH)
    )
    with pytest.raises(RetryableError) as exc:
        c.get("/x")
    assert isinstance(exc.value, RateLimitedError) and exc.value.retry_after == 7.0


def test_429_without_retry_after_is_retryable(router: respx.MockRouter) -> None:
    router.get("/x").respond(429)
    with write_client(BASE, AUTH) as c, pytest.raises(RateLimitedError) as exc:
        c.get("/x")
    assert exc.value.retry_after is None


def test_5xx_is_retryable(router: respx.MockRouter) -> None:
    router.get("/x").respond(503)
    with write_client(BASE, AUTH) as c, pytest.raises(RetryableError):
        c.get("/x")


def test_404_is_permanent(router: respx.MockRouter) -> None:
    router.get("/x").respond(404)
    with write_client(BASE, AUTH) as c, pytest.raises(PermanentError) as exc:
        c.get("/x")
    assert isinstance(exc.value, NotFoundError)


def test_other_4xx_is_permanent_not_not_found(router: respx.MockRouter) -> None:
    router.get("/x").respond(403)
    with write_client(BASE, AUTH) as c, pytest.raises(PermanentError) as exc:
        c.get("/x")
    assert not isinstance(exc.value, NotFoundError)


@pytest.mark.parametrize("status", [301, 302, 304])
def test_3xx_is_permanent(status: int, router: respx.MockRouter) -> None:
    router.get("/x").respond(status, headers={"Location": "https://evil.example/"})
    with write_client(BASE, AUTH) as c, pytest.raises(PermanentError):
        c.get("/x")


@pytest.mark.parametrize(
    "exc", [httpx.ConnectTimeout("t"), httpx.ConnectError("c"), httpx.ReadError("r")]
)
@pytest.mark.parametrize("factory", ["ro", "rw"])
def test_transport_errors_are_retryable(
    exc: Exception, factory: str, router: respx.MockRouter
) -> None:
    router.get("/x").mock(side_effect=exc)
    c = (
        read_only_client(BASE, AUTH, allowed_post_paths=ALLOWED)
        if factory == "ro"
        else write_client(BASE, AUTH)
    )
    with pytest.raises(RetryableError):
        c.get("/x")


def test_write_attempt_is_not_swallowed_as_retryable(router: respx.MockRouter) -> None:
    with read_only_client(BASE, AUTH, allowed_post_paths=ALLOWED) as c:
        with pytest.raises(WriteAttemptError):
            c.post("/nope", json={})
