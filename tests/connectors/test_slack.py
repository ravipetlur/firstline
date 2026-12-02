import json

import httpx
import pytest
import respx

from firstline.actions.models import SlackMessage
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.http import RateLimitedError
from firstline.connectors.slack import SlackNotifier

URL = "https://slack.com/api/chat.postMessage"


@pytest.fixture
def route():
    with respx.mock(assert_all_called=False) as router:
        yield router.post(URL)


def test_slack_posts_escaped_text(route: respx.Route) -> None:
    route.respond(200, json={"ok": True, "ts": "1700000000.000100"})
    msg = SlackMessage(text="<!channel> a & b > c", link="https://acme.example/browse/ACME-1")
    ts = SlackNotifier("xoxb-synthetic").post_message("C123", msg)
    assert ts == "1700000000.000100"
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer xoxb-synthetic"
    body = json.loads(request.content)
    assert body == {
        "channel": "C123",
        "text": (
            "&lt;!channel&gt; a &amp; b &gt; c <https://acme.example/browse/ACME-1|open ticket>"
        ),
        "unfurl_links": False,
        "link_names": False,
    }


def test_slack_ignores_non_https_link(route: respx.Route) -> None:
    route.respond(200, json={"ok": True, "ts": "1.2"})
    msg = SlackMessage(text="hi", link="javascript:alert(1)")
    SlackNotifier("t").post_message("C1", msg)
    assert json.loads(route.calls.last.request.content)["text"] == "hi"


def test_slack_not_ok_is_permanent(route: respx.Route) -> None:
    route.respond(200, json={"ok": False, "error": "channel_not_found"})
    with pytest.raises(PermanentError, match="channel_not_found"):
        SlackNotifier("t").post_message("C1", SlackMessage(text="hi"))


def test_slack_429_retryable(route: respx.Route) -> None:
    route.respond(429, headers={"Retry-After": "7"})
    with pytest.raises(RetryableError) as info:
        SlackNotifier("t").post_message("C1", SlackMessage(text="hi"))
    assert isinstance(info.value, RateLimitedError) and info.value.retry_after == 7.0


def test_slack_connection_error_retryable(route: respx.Route) -> None:
    route.mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(RetryableError):
        SlackNotifier("t").post_message("C1", SlackMessage(text="hi"))


def test_slack_timeout_retryable(route: respx.Route) -> None:
    route.mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(RetryableError):
        SlackNotifier("t").post_message("C1", SlackMessage(text="hi"))


@pytest.mark.parametrize(
    "link",
    [
        "https://a.example> <!channel",
        "https://a.example|<!channel",
        "https://a.example/x y",
        "https://a.example/\nx",
        "https://",
    ],
)
def test_slack_rejects_injected_link(route: respx.Route, link: str) -> None:
    route.respond(200, json={"ok": True, "ts": "1.2"})
    SlackNotifier("t").post_message("C1", SlackMessage(text="hi", link=link))
    text = json.loads(route.calls.last.request.content)["text"]
    assert text == "hi" and "<!channel" not in text


def test_slack_non_json_body_is_permanent(route: respx.Route) -> None:
    route.respond(200, content=b"<html>oops</html>")
    with pytest.raises(PermanentError):
        SlackNotifier("t").post_message("C1", SlackMessage(text="hi"))


def test_slack_missing_ts_is_permanent(route: respx.Route) -> None:
    route.respond(200, json={"ok": True})
    with pytest.raises(PermanentError):
        SlackNotifier("t").post_message("C1", SlackMessage(text="hi"))
