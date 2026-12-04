"""What the provider adapters share: the fixed texts a `converse` call can give, and the mapping
of a `converse` call's errors for the Anthropic and OpenAI SDKs, which raise the same shapes
(an `APIConnectionError` with the transport error chained, an `APIStatusError` with a status).

Every message is fixed text or an exception's type name: never vendor text, which can echo the
request. The caller raises the result `from None`, so nothing vendor-made is chained either.
"""

from __future__ import annotations

import httpx2

from firstline.llm.types import LLMRejected, LLMRetryable

__all__ = [
    "CUT_OFF",
    "FOREIGN_STATE",
    "NOT_OBJECT",
    "REFUSED",
    "connection_error",
    "status_error",
]

CUT_OFF = "the call was cut off at the output token limit"
NOT_OBJECT = "the call's arguments are not a JSON object"
REFUSED = "the model refused the request"
# Only the adapter that made an assistant turn's state reads it (a turn with no state is rebuilt
# from its text and calls).
FOREIGN_STATE = "an assistant turn holds another provider's state"


def connection_error(exc: Exception) -> LLMRetryable:
    """An `APIConnectionError` (`APITimeoutError` included): unbilled only when the connection
    was never made (refused, or the connect timed out), which the SDK chains as the `httpx2`
    `ConnectError` or `ConnectTimeout`; a read timeout or a dropped connection may be billed."""
    unsent = isinstance(exc.__cause__, httpx2.ConnectError | httpx2.ConnectTimeout)
    return LLMRetryable(type(exc).__name__, maybe_billed=not unsent)


def status_error(exc: Exception, status: int) -> LLMRetryable | LLMRejected | None:
    """An `APIStatusError`: 429 and 5xx are retryable and unbilled, any other 4xx is rejected
    with its status; None for anything else (the caller re-raises it)."""
    if status == 429 or status >= 500:
        return LLMRetryable(type(exc).__name__, maybe_billed=False)
    if status >= 400:
        return LLMRejected(status)
    return None
