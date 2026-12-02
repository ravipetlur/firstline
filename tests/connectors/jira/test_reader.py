import json
from datetime import UTC, datetime

import httpx
import pytest
import respx
from contract.ticket_reader_contract import TicketReaderContract
from jira_support import SITE, issues, load, make_cfg, make_router

from firstline.connectors.base import PermanentError, RetryableError, TicketReader
from firstline.connectors.http import RateLimitedError, WriteAttemptError, read_only_client
from firstline.connectors.jira.reader import JiraReader


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_TOKEN", "synthetic-token")


@pytest.fixture
def router():
    with make_router() as r:
        yield r


class TestJiraReader(TicketReaderContract):
    __test__ = True

    @pytest.fixture
    def reader(self, router: respx.MockRouter) -> JiraReader:
        return JiraReader(make_cfg())


def test_implements_protocol(router: respx.MockRouter) -> None:
    r: TicketReader = JiraReader(make_cfg())
    assert r.source == "jira"


def test_poll_formats_since_in_account_timezone(router: respx.MockRouter) -> None:
    reader = JiraReader(make_cfg())
    reader.poll(datetime(2026, 12, 1, 15, 30, 45, tzinfo=UTC))
    reader.poll(datetime(2026, 12, 1, 16, 0, tzinfo=UTC))
    assert router.routes["myself"].call_count == 1  # time zone read once
    body = json.loads(router.routes["search"].calls[0].request.content)
    assert body["jql"] == (
        'project in (ACME, PLAIN) AND updated >= "2026/12/01 10:30" ORDER BY updated ASC'
    )
    assert body["fields"] == ["updated"]


def test_poll_falls_back_to_utc_without_timezone() -> None:
    with make_router(tz=None) as router:
        JiraReader(make_cfg()).poll(datetime(2026, 12, 1, 15, 30, tzinfo=UTC))
        body = json.loads(router.routes["search"].calls[0].request.content)
        assert 'updated >= "2026/12/01 15:30"' in body["jql"]


def test_poll_rejects_naive_since(router: respx.MockRouter) -> None:
    with pytest.raises(ValueError):
        JiraReader(make_cfg()).poll(datetime(2026, 12, 1))


def test_poll_rejects_unsafe_project_keys() -> None:
    with pytest.raises(ValueError):
        JiraReader(make_cfg(projects=["ACME) OR (project = X"]))


def test_poll_follows_next_page_token(router: respx.MockRouter) -> None:
    router.routes["search"].side_effect = [
        httpx.Response(200, json={"issues": [{"key": "ACME-101"}], "nextPageToken": "tok-2"}),
        httpx.Response(200, json={"issues": [{"key": "ACME-102"}]}),
    ]
    keys = JiraReader(make_cfg()).poll(datetime(2000, 1, 1, tzinfo=UTC))
    assert keys == ["ACME-101", "ACME-102"]
    second = json.loads(router.routes["search"].calls[1].request.content)
    assert second["nextPageToken"] == "tok-2"
    assert "nextPageToken" not in json.loads(router.routes["search"].calls[0].request.content)


def test_get_case_converts_adf_and_maps_comments(router: respx.MockRouter) -> None:
    case = JiraReader(make_cfg()).get_case("ACME-101")
    assert case.source == "jira" and case.key == "ACME-101"
    assert case.title == "Label printer offline after firmware update"
    assert "cc @Dana Reyes" in case.body and "- Firmware 4.2 installed" in case.body
    assert "ERR 0x31 spooler halted" in case.body
    assert case.status == "Waiting for support"
    assert case.updated == datetime(2026, 11, 30, 14, 5, tzinfo=UTC)
    assert case.url == f"{SITE}/browse/ACME-101"
    assert case.fields == {
        "labels": "printer,hardware",
        "priority": "High",
        "reporter": "acc-cust-1",
    }
    by_id = {c.id: c for c in case.comments}
    assert by_id["20001"].author_id == "acc-cust-1" and by_id["20001"].internal is False
    assert by_id["20002"].internal is True
    assert by_id["20002"].created == datetime(2026, 11, 30, 13, 30, tzinfo=UTC)
    assert "firstline:run=run-aaa" in by_id["20002"].body.splitlines()


def test_get_case_null_description(router: respx.MockRouter) -> None:
    case = JiraReader(make_cfg()).get_case("ACME-102")
    assert case.body == "" and case.comments == []


def test_visibility_restricted_comment_is_internal(router: respx.MockRouter) -> None:
    case = JiraReader(make_cfg()).get_case("PLAIN-7")
    by_id = {c.id: c for c in case.comments}
    assert by_id["30002"].internal is True and by_id["30001"].internal is False


def test_requests_carry_basic_auth_and_only_read(router: respx.MockRouter) -> None:
    JiraReader(make_cfg()).get_case("ACME-101")
    req = router.routes["issue"].calls[0].request
    assert req.headers["Authorization"].startswith("Basic ")
    assert (
        req.url.params["fields"]
        == "summary,description,status,updated,comment,labels,priority,reporter"
    )
    assert req.method == "GET"


def test_reader_cannot_write(router: respx.MockRouter) -> None:
    reader = JiraReader(make_cfg())
    client = reader._client  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(WriteAttemptError):
        client.post("/rest/api/3/issue/ACME-101/comment", json={"body": "x"})
    with pytest.raises(WriteAttemptError):
        client.delete("/rest/api/3/issue/ACME-101")
    assert all(
        c.request.method == "GET" or c.request.url.path.endswith("/search/jql")
        for c in router.calls
    )


def test_429_is_retryable_with_retry_after(router: respx.MockRouter) -> None:
    router.routes["issue"].side_effect = [httpx.Response(429, headers={"Retry-After": "7"})]
    with pytest.raises(RetryableError) as exc:
        JiraReader(make_cfg()).get_case("ACME-101")
    assert isinstance(exc.value, RateLimitedError) and exc.value.retry_after == 7.0


def test_injected_client_is_used(router: respx.MockRouter) -> None:
    client = read_only_client(
        SITE, httpx.BasicAuth("a", "b"), allowed_post_paths=frozenset({"/rest/api/3/search/jql"})
    )
    assert JiraReader(make_cfg(), client=client).get_case("ACME-102").key == "ACME-102"


def test_unknown_key_is_permanent(router: respx.MockRouter) -> None:
    with pytest.raises(PermanentError):
        JiraReader(make_cfg()).get_case("NOPE-1")


def test_payload_helpers_load() -> None:
    assert load("myself.json")["timeZone"] and issues()


def test_poll_stops_on_repeated_next_page_token(router: respx.MockRouter) -> None:
    router.routes["search"].side_effect = [
        httpx.Response(200, json={"issues": [{"key": "ACME-101"}], "nextPageToken": "t1"}),
        httpx.Response(200, json={"issues": [{"key": "ACME-102"}], "nextPageToken": "t1"}),
    ]
    with pytest.raises(PermanentError, match="repeated"):
        JiraReader(make_cfg()).poll(datetime(2000, 1, 1, tzinfo=UTC))
    assert router.routes["search"].call_count == 2


def test_poll_caps_page_count(router: respx.MockRouter) -> None:
    counter = iter(range(10_000))

    def endless(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"issues": [], "nextPageToken": f"t{next(counter)}"})

    router.routes["search"].side_effect = endless
    with pytest.raises(PermanentError, match="pages"):
        JiraReader(make_cfg()).poll(datetime(2000, 1, 1, tzinfo=UTC))
    assert router.routes["search"].call_count == 1000


@pytest.mark.parametrize(
    "key", ["acme-1", "ACME-1/../x", "ACME-1?x=1", "ACME", "A CME-1", "1ACME-2", ""]
)
def test_invalid_issue_key_is_permanent_and_sends_nothing(
    key: str, router: respx.MockRouter
) -> None:
    with pytest.raises(PermanentError):
        JiraReader(make_cfg()).get_case(key)
    assert router.calls.call_count == 0


def test_transport_error_is_retryable(router: respx.MockRouter) -> None:
    router.routes["issue"].side_effect = httpx.ReadTimeout("slow")
    with pytest.raises(RetryableError):
        JiraReader(make_cfg()).get_case("ACME-101")
