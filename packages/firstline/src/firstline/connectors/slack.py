"""Slack notifier. Defines `post_message`; only `actions/writeback.py` may call it.

The call restriction is AST-enforced by tests/test_write_path_enforcement.py.
"""

from __future__ import annotations

import re
from typing import Any, cast

import httpx

from firstline.actions.models import SlackMessage
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.http import write_client

_BASE_URL = "https://slack.com"
_POST_PATH = "/api/chat.postMessage"
_SAFE_LINK = re.compile(r"https://[^\s<>|\x00-\x1f\x7f]+")


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackNotifier:
    def __init__(self, token: str, *, client: httpx.Client | None = None) -> None:
        self._client = client or write_client(_BASE_URL, httpx.Auth())
        self._token = token

    def post_message(self, channel: str, message: SlackMessage) -> str:
        text = _escape(message.text)
        if message.link is not None and _SAFE_LINK.fullmatch(message.link):
            text = f"{text} <{message.link}|open ticket>"
        payload = {"channel": channel, "text": text, "unfurl_links": False, "link_names": False}
        try:
            response = self._client.post(
                _POST_PATH,
                json=payload,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except httpx.TransportError as exc:  # timeouts and connection failures
            raise RetryableError(f"slack unreachable: {type(exc).__name__}") from exc
        try:
            raw: Any = response.json()
        except ValueError as exc:
            raise PermanentError("slack returned a non-JSON response") from exc
        if not isinstance(raw, dict):
            raise PermanentError("slack returned an unexpected response")
        data = cast(dict[str, Any], raw)
        if not data.get("ok"):
            raise PermanentError(str(data.get("error", "unknown_error")))
        ts = data.get("ts")
        if not isinstance(ts, str) or not ts:
            raise PermanentError("slack response is missing ts")
        return ts
