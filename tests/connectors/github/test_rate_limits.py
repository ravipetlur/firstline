from datetime import UTC, datetime, timedelta

import pytest
import respx
from contract.github_api import REPO, make_cfg, make_router
from contract.ticket_reader_contract import LONG_AGO

from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.github.issues import GitHubIssuesReader, GitHubRateLimitedError
from firstline.connectors.http import RateLimitedError

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
KEY7 = f"{REPO}#7"


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")


@pytest.fixture
def router():
    with make_router() as r:
        yield r


def _reader() -> GitHubIssuesReader:
    return GitHubIssuesReader(make_cfg(), clock=lambda: NOW)


def _epoch(offset_seconds: int) -> str:
    return str(int((NOW + timedelta(seconds=offset_seconds)).timestamp()))


def test_primary_limit_403_carries_reset(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(
        403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": _epoch(90)}
    )
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert isinstance(info.value, RetryableError)
    assert info.value.reset_at == NOW + timedelta(seconds=90)
    assert info.value.retry_after == 90.0


def test_secondary_limit_retry_after(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(
        403, headers={"retry-after": "30", "x-ratelimit-remaining": "4000"}
    )
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.reset_at == NOW + timedelta(seconds=30)
    assert info.value.retry_after == 30.0


def test_429_with_reset_header(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(
        429, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": _epoch(45)}
    )
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.reset_at == NOW + timedelta(seconds=45)
    assert info.value.retry_after == 45.0


def test_429_without_headers_is_still_rate_limited(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(429)
    with pytest.raises(RateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.retry_after is None


def test_reset_in_the_past_clamps_to_zero(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(
        403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": _epoch(-10)}
    )
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.retry_after == 0.0


def test_plain_403_is_permanent(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(403, headers={"x-ratelimit-remaining": "4999"})
    with pytest.raises(PermanentError) as info:
        _reader().get_case(KEY7)
    assert not isinstance(info.value, RetryableError)


def test_rate_limit_during_poll(router: respx.MockRouter) -> None:
    router.routes["list"].respond(
        403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": _epoch(60)}
    )
    with pytest.raises(GitHubRateLimitedError):
        _reader().poll(LONG_AGO)


def test_unparsable_headers(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(
        403,
        headers={
            "x-ratelimit-remaining": "0",
            "x-ratelimit-reset": "soon",
            "retry-after": "later",
        },
    )
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.reset_at is None
    assert info.value.retry_after is None


def test_list_endpoint_returning_object_is_permanent(router: respx.MockRouter) -> None:
    router.routes["list"].respond(200, json={"message": "x"})
    with pytest.raises(PermanentError, match="/issues"):
        _reader().poll(LONG_AGO)


def test_issue_endpoint_returning_list_is_permanent(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(200, json=[])
    with pytest.raises(PermanentError, match="/issues/7"):
        _reader().get_case(KEY7)


@pytest.mark.parametrize("bad", ["inf", "nan", "-inf"])
def test_retry_after_inf_and_nan_are_unparsable(router: respx.MockRouter, bad: str) -> None:
    router.routes["issue"].respond(
        403, headers={"x-ratelimit-remaining": "0", "retry-after": bad, "x-ratelimit-reset": bad}
    )
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.reset_at is None
    assert info.value.retry_after is None


def test_huge_retry_after_is_clamped(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(403, headers={"retry-after": "1e15"})
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.retry_after == 86400.0
    assert info.value.reset_at == NOW + timedelta(seconds=86400)


def test_429_with_retry_after_only(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(429, headers={"retry-after": "12"})
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.retry_after == 12.0
    assert info.value.reset_at == NOW + timedelta(seconds=12)


def test_bad_reset_falls_back_to_retry_after(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(
        403,
        headers={
            "x-ratelimit-remaining": "0",
            "retry-after": "20",
            "x-ratelimit-reset": "soon",
        },
    )
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.reset_at == NOW + timedelta(seconds=20)


def test_secondary_limit_in_body_is_rate_limited(router: respx.MockRouter) -> None:
    router.routes["issue"].respond(
        403,
        headers={"x-ratelimit-remaining": "4999"},
        json={
            "message": "You have exceeded a secondary rate limit. "
            "Please wait a few minutes before you try again."
        },
    )
    with pytest.raises(GitHubRateLimitedError) as info:
        _reader().get_case(KEY7)
    assert info.value.retry_after == 60.0
    assert info.value.reset_at == NOW + timedelta(seconds=60)
