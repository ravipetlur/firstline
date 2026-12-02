import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
import respx
from contract.github_api import API, REPO, REPO2, comments, issues, make_cfg, make_router
from contract.ticket_reader_contract import LONG_AGO, TicketReaderContract

from firstline.case import case_revision
from firstline.connectors.base import PermanentError, RetryableError, TicketReader
from firstline.connectors.github.issues import (
    API_VERSION,
    MAX_COMMENT_PAGES,
    MAX_PAGES,
    GitHubIssuesReader,
    GitHubRateLimitedError,
)
from firstline.connectors.http import NotFoundError, WriteAttemptError, read_only_client

KEY7 = f"{REPO}#7"
KEY8 = f"{REPO}#8"
KEY_DOCS3 = f"{REPO2}#3"
NEXT = {"Link": f'<{API}/repos/{REPO}/issues?page=999>; rel="next"'}


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")


@pytest.fixture
def router():
    with make_router() as r:
        yield r


class TestGitHubReader(TicketReaderContract):
    __test__ = True

    @pytest.fixture
    def reader(self, router: respx.MockRouter) -> GitHubIssuesReader:
        return GitHubIssuesReader(make_cfg())


def test_implements_protocol(router: respx.MockRouter) -> None:
    r: TicketReader = GitHubIssuesReader(make_cfg())
    assert r.source == "github"


def test_poll_sends_utc_second_and_list_params(router: respx.MockRouter) -> None:
    tz = timezone(timedelta(hours=-5))
    GitHubIssuesReader(make_cfg()).poll(datetime(2026, 12, 1, 15, 30, 45, 123456, tzinfo=tz))
    request = router.routes["list"].calls[0].request
    assert request.method == "GET"
    assert dict(request.url.params) == {
        "state": "all",
        "sort": "updated",
        "direction": "asc",
        "per_page": "100",
        "page": "1",
        "since": "2026-12-01T20:30:45Z",
    }


def test_poll_merges_repos_sorted_and_drops_pull_requests(router: respx.MockRouter) -> None:
    keys = GitHubIssuesReader(make_cfg()).poll(LONG_AGO)
    assert keys == [KEY8, KEY7, KEY_DOCS3]
    assert f"{REPO}#9" not in keys


def test_poll_follows_pages_by_number() -> None:
    with make_router(page_size=1) as router:
        keys = GitHubIssuesReader(make_cfg(repos=[REPO])).poll(LONG_AGO)
        assert keys == [KEY8, KEY7]
        calls = router.routes["list"].calls
        assert [c.request.url.params["page"] for c in calls] == ["1", "2", "3"]
        for c in router.calls:
            assert c.request.url.host == "api.github.com"
            assert c.request.url.path.startswith("/repos/")


def test_poll_caps_page_count(router: respx.MockRouter) -> None:
    item = {"number": 1, "updated_at": "2026-12-01T00:00:00Z"}
    router.routes["list"].side_effect = lambda request, **_: httpx.Response(
        200, json=[item], headers=NEXT
    )
    with pytest.raises(PermanentError, match="pages"):
        GitHubIssuesReader(make_cfg()).poll(LONG_AGO)
    assert router.routes["list"].call_count == MAX_PAGES * len(make_cfg().repos)


def test_poll_rejects_naive_since(router: respx.MockRouter) -> None:
    with pytest.raises(ValueError):
        GitHubIssuesReader(make_cfg()).poll(datetime(2026, 12, 1))


def test_get_case_maps_issue_and_comments(router: respx.MockRouter) -> None:
    case = GitHubIssuesReader(make_cfg()).get_case(KEY7)
    raw = issues()[KEY7]
    assert case.source == "github" and case.key == KEY7
    assert case.title == raw["title"] and case.body == raw["body"]
    assert case.status == "open"
    assert case.fields == {"labels": "bug,webhooks", "milestone": "v2.4", "reporter": "100201"}
    assert case.url == "https://github.com/example-org/widget-api/issues/7"
    assert case.updated == datetime(2026, 11, 30, 14, 5, tzinfo=UTC)
    assert [(c.id, c.author_id) for c in case.comments] == [("5001", "100202"), ("5002", "900001")]
    assert all(c.internal is False for c in case.comments)


def test_get_case_null_body_string_labels_no_milestone_ghost_user(
    router: respx.MockRouter,
) -> None:
    case = GitHubIssuesReader(make_cfg()).get_case(KEY8)
    assert case.body == ""
    assert case.status == "closed"
    assert case.fields["labels"] == "documentation"
    assert "milestone" not in case.fields
    assert [c.author_id for c in case.comments] == [""]


def test_get_case_skips_comments_request_when_count_is_zero(router: respx.MockRouter) -> None:
    case = GitHubIssuesReader(make_cfg()).get_case(KEY_DOCS3)
    assert case.comments == []
    assert router.routes["comments"].call_count == 0


def test_comment_pages_capped(router: respx.MockRouter) -> None:
    one = comments()[KEY7][0]
    router.routes["comments"].side_effect = lambda request, **_: httpx.Response(
        200, json=[one], headers=NEXT
    )
    with pytest.raises(PermanentError, match="pages"):
        GitHubIssuesReader(make_cfg()).get_case(KEY7)
    assert router.routes["comments"].call_count == MAX_COMMENT_PAGES


def test_bot_comment_does_not_change_revision(router: respx.MockRouter) -> None:
    case = GitHubIssuesReader(make_cfg()).get_case(KEY7)
    bots = frozenset({"900001"})
    without = case.model_copy(update={"comments": [c for c in case.comments if c.id != "5002"]})
    assert case_revision(case, bot_account_ids=bots) == case_revision(without, bot_account_ids=bots)
    assert case_revision(case, bot_account_ids=frozenset()) != case_revision(
        without, bot_account_ids=frozenset()
    )


def test_pull_request_key_is_permanent(router: respx.MockRouter) -> None:
    with pytest.raises(PermanentError, match="pull request"):
        GitHubIssuesReader(make_cfg()).get_case(f"{REPO}#9")


def test_key_case_is_canonicalised(router: respx.MockRouter) -> None:
    assert GitHubIssuesReader(make_cfg()).get_case("Example-Org/Widget-API#7").key == KEY7


@pytest.mark.parametrize(
    "key",
    [
        "",
        "example-org/widget-api",
        "example-org/widget-api#0",
        "example-org/widget-api#-1",
        "example-org/widget-api#7?x=1",
        "example-org/..#1",
        "example-org/widget-api/../x#1",
        "other-org/widget-api#7",
        "DOES-NOT-EXIST-999",
        "example-org/widget-api#12345678901",
        "example-org/widget%2Fapi#1",
        "example-org/.#1",
        "example-org/widget-api/extra#1",
    ],
)
def test_invalid_keys_are_permanent_and_send_nothing(router: respx.MockRouter, key: str) -> None:
    with pytest.raises(PermanentError):
        GitHubIssuesReader(make_cfg()).get_case(key)
    assert router.calls.call_count == 0


@pytest.mark.parametrize("status", [301, 410])
def test_transferred_and_deleted_issue_are_permanent(router: respx.MockRouter, status: int) -> None:
    router.routes["issue"].respond(status, headers={"Location": f"{API}/repositories/1/issues/7"})
    with pytest.raises(PermanentError) as info:
        GitHubIssuesReader(make_cfg()).get_case(KEY7)
    assert not isinstance(info.value, NotFoundError)


def test_unknown_issue_is_not_found(router: respx.MockRouter) -> None:
    with pytest.raises(NotFoundError):
        GitHubIssuesReader(make_cfg()).get_case(f"{REPO}#404")


def test_requests_carry_bearer_token_and_github_headers(router: respx.MockRouter) -> None:
    GitHubIssuesReader(make_cfg()).get_case(KEY7)
    assert router.calls.call_count > 0
    for call in router.calls:
        headers = call.request.headers
        assert headers["Authorization"] == "Bearer synthetic-token"
        assert headers["Accept"] == "application/vnd.github+json"
        assert headers["X-GitHub-Api-Version"] == API_VERSION == "2022-11-28"


def test_reader_cannot_write(router: respx.MockRouter) -> None:
    reader = GitHubIssuesReader(make_cfg())
    path = "/repos/example-org/widget-api/issues/7/comments"
    client: httpx.Client = reader._client  # pyright: ignore[reportPrivateUsage]
    for send in (client.post, client.patch, client.put, client.delete):
        with pytest.raises(WriteAttemptError):
            send(path)
    reader.get_case(KEY7)
    assert router.calls.call_count > 0
    assert all(c.request.method == "GET" for c in router.calls)


def test_api_url_with_path_prefix() -> None:
    base = "https://github.example.com/api/v3"
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{base}/repos/{REPO}/issues/7").respond(200, json=issues()[KEY7])
        router.get(f"{base}/repos/{REPO}/issues/7/comments").respond(200, json=comments()[KEY7])
        cfg = make_cfg(api_url=base, web_url="https://github.example.com")
        case = GitHubIssuesReader(cfg).get_case(KEY7)
        paths = [c.request.url.path for c in router.calls]
    assert case.url == "https://github.example.com/example-org/widget-api/issues/7"
    assert paths == [f"/api/v3/repos/{REPO}/issues/7", f"/api/v3/repos/{REPO}/issues/7/comments"]


def test_repo_permissions(router: respx.MockRouter) -> None:
    reader = GitHubIssuesReader(make_cfg())
    perms = reader.repo_permissions(REPO)
    assert perms["push"] is False and perms["pull"] is True
    count = router.calls.call_count
    with pytest.raises(PermanentError):
        reader.repo_permissions("example-org/other")
    assert router.calls.call_count == count


def test_transport_error_is_retryable(router: respx.MockRouter) -> None:
    router.routes["issue"].side_effect = httpx.ReadTimeout("slow")
    with pytest.raises(RetryableError):
        GitHubIssuesReader(make_cfg()).get_case(KEY7)


def test_injected_client_is_used(router: respx.MockRouter) -> None:
    client = read_only_client(API, httpx.BasicAuth("u", "p"), allowed_post_paths=frozenset())
    reader = GitHubIssuesReader(make_cfg(), client=client)
    assert reader.get_case(KEY7).key == KEY7
    assert router.calls[0].request.headers["Authorization"].startswith("Basic ")


def _break_repo2(router: respx.MockRouter, make: Callable[[], httpx.Response]) -> None:
    """Make only REPO2's list request answer `make()`; REPO keeps the normal listing."""
    original: Any = router.routes["list"].side_effect

    def listing(request: httpx.Request, owner: str, repo: str) -> httpx.Response:
        if f"{owner}/{repo}" == REPO2:
            return make()
        return original(request, owner=owner, repo=repo)

    router.routes["list"].side_effect = listing


@pytest.mark.parametrize("status", [301, 404, 410])
def test_poll_skips_a_broken_repo(
    router: respx.MockRouter, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    _break_repo2(router, lambda: httpx.Response(status, headers={"Location": f"{API}/x"}))
    with caplog.at_level(logging.WARNING):
        keys = GitHubIssuesReader(make_cfg()).poll(LONG_AGO)
    assert keys == [KEY8, KEY7]
    assert any(
        "example-org/widget-docs" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


def test_poll_raises_when_every_repo_fails(router: respx.MockRouter) -> None:
    router.routes["list"].respond(404)
    with pytest.raises(PermanentError):
        GitHubIssuesReader(make_cfg()).poll(LONG_AGO)


def test_poll_rate_limit_still_propagates(router: respx.MockRouter) -> None:
    _break_repo2(router, lambda: httpx.Response(403, headers={"x-ratelimit-remaining": "0"}))
    with pytest.raises(GitHubRateLimitedError):
        GitHubIssuesReader(make_cfg()).poll(LONG_AGO)


def test_poll_skips_malformed_item(
    router: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    good = issues()[KEY7]
    bad = [
        {"title": "SECRET-TEXT", "updated_at": "2026-11-30T14:05:00Z"},
        {"number": 5, "title": "SECRET-TEXT"},
        {"number": 6, "updated_at": 12},
        {"number": 6, "updated_at": "garbage"},
    ]
    _break_repo2(router, lambda: httpx.Response(200, json=[*bad, good]))
    with caplog.at_level(logging.WARNING):
        keys = GitHubIssuesReader(make_cfg()).poll(LONG_AGO)
    assert KEY7 in keys
    assert any("example-org/widget-docs" in r.getMessage() for r in caplog.records)
    assert "SECRET-TEXT" not in caplog.text


@pytest.mark.parametrize("drop", ["updated_at"])
def test_get_case_malformed_issue_is_permanent(router: respx.MockRouter, drop: str) -> None:
    payload = {k: v for k, v in issues()[KEY8].items() if k != drop}
    router.routes["issue"].respond(200, json=payload)
    with pytest.raises(PermanentError, match=drop):
        GitHubIssuesReader(make_cfg()).get_case(KEY8)


@pytest.mark.parametrize("drop", ["id", "created_at"])
def test_get_case_malformed_comment_is_permanent(router: respx.MockRouter, drop: str) -> None:
    comment = {k: v for k, v in comments()[KEY8][0].items() if k != drop}
    router.routes["comments"].respond(200, json=[comment])
    with pytest.raises(PermanentError, match=drop):
        GitHubIssuesReader(make_cfg()).get_case(KEY8)


def test_repo_permissions_moved_repo_hint(router: respx.MockRouter) -> None:
    router.routes["repo"].respond(301, headers={"Location": f"{API}/repositories/1"})
    with pytest.raises(PermanentError, match="renamed or transferred"):
        GitHubIssuesReader(make_cfg()).repo_permissions(REPO)
