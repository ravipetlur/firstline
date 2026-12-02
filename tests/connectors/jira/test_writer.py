import json

import httpx
import pytest
import respx
from jira_support import SITE, make_cfg, make_router

from firstline.actions.models import Note, NoteSection
from firstline.connectors.base import (
    NoteCapability,
    NoteWriter,
    PermanentError,
    RetryableError,
    VisibilityNotConfirmedError,
)
from firstline.connectors.jira.writer import JiraNoteWriter

NOTE = Note(
    run_id="run-xyz",
    title="Triage",
    sections=[NoteSection(heading="Findings", lines=["spooler bug"])],
)
VIS = {"type": "role", "value": "Service Desk Team"}


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_TOKEN", "synthetic-token")


@pytest.fixture
def router():
    with make_router() as r:
        yield r


def test_implements_protocol(router: respx.MockRouter) -> None:
    w: NoteWriter = JiraNoteWriter(make_cfg())
    assert w is not None


def test_capability_jsm(router: respx.MockRouter) -> None:
    assert JiraNoteWriter(make_cfg()).capability("ACME-101") is NoteCapability.JSM_INTERNAL


def test_capability_plain_jira_without_visibility(router: respx.MockRouter) -> None:
    assert JiraNoteWriter(make_cfg()).capability("PLAIN-7") is NoteCapability.UNSUPPORTED


def test_capability_plain_jira_with_visibility(router: respx.MockRouter) -> None:
    w = JiraNoteWriter(make_cfg(restricted_visibility=VIS))
    assert w.capability("PLAIN-7") is NoteCapability.RESTRICTED_VISIBILITY


def test_capability_cached_per_project(router: respx.MockRouter) -> None:
    w = JiraNoteWriter(make_cfg())
    w.capability("ACME-101")
    w.capability("ACME-102")
    assert router.routes["jsm"].call_count == 1


def test_capability_other_errors_propagate(router: respx.MockRouter) -> None:
    router.routes["jsm"].side_effect = [httpx.Response(503)]
    with pytest.raises(RetryableError):
        JiraNoteWriter(make_cfg()).capability("ACME-101")
    router.routes["jsm"].side_effect = [httpx.Response(403)]
    with pytest.raises(PermanentError):
        JiraNoteWriter(make_cfg()).capability("ACME-101")


def test_jsm_note_posts_public_false(router: respx.MockRouter) -> None:
    route = router.post("/rest/servicedeskapi/request/ACME-101/comment").respond(
        201, json={"id": "555", "public": False}
    )
    assert JiraNoteWriter(make_cfg()).post_internal_note("ACME-101", NOTE) == "555"
    body = json.loads(route.calls[0].request.content)
    assert body["public"] is False
    assert body["body"].splitlines()[-1] == NOTE.marker


def test_restricted_note_posts_visibility(router: respx.MockRouter) -> None:
    route = router.post("/rest/api/3/issue/PLAIN-7/comment").respond(
        201, json={"id": "777", "visibility": VIS}
    )
    w = JiraNoteWriter(make_cfg(restricted_visibility=VIS))
    assert w.post_internal_note("PLAIN-7", NOTE) == "777"
    body = json.loads(route.calls[0].request.content)
    assert body["visibility"] == VIS
    assert body["body"]["type"] == "doc"


def test_unsupported_refuses_without_any_post(router: respx.MockRouter) -> None:
    with pytest.raises(PermanentError, match="UNSUPPORTED"):
        JiraNoteWriter(make_cfg()).post_internal_note("PLAIN-7", NOTE)
    assert not [c for c in router.calls if c.request.method == "POST"]


def test_find_note_by_marker(router: respx.MockRouter) -> None:
    w = JiraNoteWriter(make_cfg())
    assert w.find_note_by_marker("ACME-101", "firstline:run=run-aaa") == "20002"
    assert w.find_note_by_marker("ACME-101", "firstline:run=run-bot") == "20004"  # bot author
    assert w.find_note_by_marker("ACME-101", "firstline:run=run-none") is None


def test_find_note_ignores_public_customer_marker(router: respx.MockRouter) -> None:
    w = JiraNoteWriter(make_cfg())
    assert w.find_note_by_marker("ACME-101", "firstline:run=run-spoof") is None
    assert w.find_note_by_marker("PLAIN-7", "firstline:run=run-plainpub") is None
    assert w.find_note_by_marker("PLAIN-7", "firstline:run=run-plain") == "30002"


def test_find_note_requires_exact_line(router: respx.MockRouter) -> None:
    w = JiraNoteWriter(make_cfg())
    assert w.find_note_by_marker("ACME-101", "firstline:run=run-a") is None


def test_find_note_pages_comments(router: respx.MockRouter) -> None:
    router.routes["comments"].side_effect = [
        httpx.Response(
            200,
            json={
                "startAt": 0,
                "maxResults": 1,
                "total": 2,
                "comments": [
                    {
                        "id": "1",
                        "author": {"accountId": "acc-bot-1"},
                        "created": "2026-11-30T13:00:00.000+0000",
                        "body": {"type": "doc", "version": 1, "content": []},
                    }
                ],
            },
        ),
        httpx.Response(
            200,
            json={
                "startAt": 1,
                "maxResults": 1,
                "total": 2,
                "comments": [
                    {
                        "id": "2",
                        "author": {"accountId": "acc-bot-1"},
                        "created": "2026-11-30T13:00:00.000+0000",
                        "body": {
                            "type": "doc",
                            "version": 1,
                            "content": [
                                {
                                    "type": "paragraph",
                                    "content": [{"type": "text", "text": "firstline:run=p2"}],
                                }
                            ],
                        },
                    }
                ],
            },
        ),
    ]
    assert JiraNoteWriter(make_cfg()).find_note_by_marker("ACME-101", "firstline:run=p2") == "2"
    assert router.routes["comments"].call_count == 2


def test_find_note_pages_past_total_until_empty_or_last(router: respx.MockRouter) -> None:
    def page(i: int, **extra: object) -> httpx.Response:
        body = {
            "id": str(i),
            "author": {"accountId": "acc-bot-1"},
            "created": "2026-11-30T13:00:00.000+0000",
            "body": {"type": "doc", "version": 1, "content": []},
        }
        return httpx.Response(
            200, json={"startAt": i, "maxResults": 1, "total": 1, "comments": [body], **extra}
        )

    router.routes["comments"].side_effect = [
        page(0),
        page(1),
        httpx.Response(200, json={"startAt": 2, "maxResults": 1, "total": 1, "comments": []}),
    ]
    assert JiraNoteWriter(make_cfg()).find_note_by_marker("ACME-101", "firstline:run=zz") is None
    assert router.routes["comments"].call_count == 3
    router.routes["comments"].reset()
    router.routes["comments"].side_effect = [page(0, isLast=True)]
    assert JiraNoteWriter(make_cfg()).find_note_by_marker("ACME-101", "firstline:run=zz") is None
    assert router.routes["comments"].call_count == 1


def test_find_note_caps_pages(router: respx.MockRouter) -> None:
    router.routes["comments"].side_effect = lambda request, key: httpx.Response(
        200,
        json={
            "startAt": 0,
            "maxResults": 1,
            "total": 1,
            "comments": [
                {
                    "id": "9",
                    "author": {"accountId": "x"},
                    "created": "2026-11-30T13:00:00.000+0000",
                    "body": "y",
                }
            ],
        },
    )
    with pytest.raises(PermanentError, match="pages"):
        JiraNoteWriter(make_cfg()).find_note_by_marker("ACME-101", "firstline:run=zz")
    assert router.routes["comments"].call_count == 1000


def test_negative_capability_is_per_issue_not_per_project(router: respx.MockRouter) -> None:
    w = JiraNoteWriter(make_cfg())
    assert w.capability("ACME-999") is NoteCapability.UNSUPPORTED
    assert w.capability("ACME-101") is NoteCapability.JSM_INTERNAL
    assert router.routes["jsm"].call_count == 2
    assert w.capability("ACME-102") is NoteCapability.JSM_INTERNAL
    assert router.routes["jsm"].call_count == 2


def test_negative_capability_is_not_cached(router: respx.MockRouter) -> None:
    w = JiraNoteWriter(make_cfg())
    w.capability("PLAIN-7")
    w.capability("PLAIN-7")
    assert router.routes["jsm"].call_count == 2


@pytest.mark.parametrize("resp", [{"id": "9", "public": True}, {"id": "9"}])
def test_jsm_public_or_missing_flag_raises_and_logs(
    resp: dict[str, object], router: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    router.post("/rest/servicedeskapi/request/ACME-101/comment").respond(201, json=resp)
    with pytest.raises(PermanentError, match="public comment created"):
        JiraNoteWriter(make_cfg()).post_internal_note("ACME-101", NOTE)
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_writer_invalid_key_and_transport_error(router: respx.MockRouter) -> None:
    w = JiraNoteWriter(make_cfg())
    with pytest.raises(PermanentError):
        w.capability("ACME-1/../../x")
    with pytest.raises(PermanentError):
        w.find_note_by_marker("bad key", "firstline:run=a")
    router.routes["jsm"].side_effect = httpx.ConnectError("down")
    with pytest.raises(RetryableError):
        w.capability("ACME-101")


def test_site_constant() -> None:
    assert SITE.endswith("atlassian.net")


@pytest.mark.parametrize("resp", [{"id": "778"}, {"id": "778", "visibility": None}])
def test_restricted_note_without_visibility_in_response_raises(
    resp: dict[str, object], router: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    router.post("/rest/api/3/issue/PLAIN-7/comment").respond(201, json=resp)
    w = JiraNoteWriter(make_cfg(restricted_visibility=VIS))
    with pytest.raises(VisibilityNotConfirmedError, match="visibility"):
        w.post_internal_note("PLAIN-7", NOTE)
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_jsm_public_flag_error_is_visibility_error(router: respx.MockRouter) -> None:
    router.post("/rest/servicedeskapi/request/ACME-101/comment").respond(201, json={"id": "9"})
    with pytest.raises(VisibilityNotConfirmedError):
        JiraNoteWriter(make_cfg()).post_internal_note("ACME-101", NOTE)
