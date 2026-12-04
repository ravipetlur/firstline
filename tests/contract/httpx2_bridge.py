"""Bridge an `httpx2` client (used by the vendor SDKs) to a respx router.

respx cannot patch `httpx2`, so SDK clients get an `httpx2.MockTransport` whose handler forwards
each request to the respx router (which owns routes and call history). No network is touched.
"""

from __future__ import annotations

import httpx
import httpx2
import respx


def forward(router: respx.MockRouter, request: httpx2.Request) -> httpx2.Response:
    """Answer one `httpx2` request from the router. An `httpx` transport error a route raises
    (`ConnectError`, `ConnectTimeout`, `ReadTimeout`, `ReadError`, ...) becomes the `httpx2`
    error of the same name, which the SDKs expect."""
    forwarded = httpx.Request(
        request.method, str(request.url), headers=request.headers.raw, content=request.read()
    )
    try:
        response = router.handler(forwarded)
    except httpx.TransportError as exc:
        same: type[httpx2.TransportError] = getattr(httpx2, type(exc).__name__)
        raise same(str(exc), request=request) from exc
    return httpx2.Response(
        response.status_code, headers=response.headers.raw, content=response.content
    )


def bridge_client(router: respx.MockRouter) -> httpx2.Client:
    return httpx2.Client(transport=httpx2.MockTransport(lambda request: forward(router, request)))
