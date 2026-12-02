"""Bridge an `httpx2` client (used by the vendor SDKs) to a respx router.

respx cannot patch `httpx2`, so SDK clients get an `httpx2.MockTransport` whose handler forwards
each request to the respx router (which owns routes and call history). No network is touched.
"""

from __future__ import annotations

import httpx
import httpx2
import respx


def bridge_client(router: respx.MockRouter) -> httpx2.Client:
    def handler(request: httpx2.Request) -> httpx2.Response:
        forwarded = httpx.Request(
            request.method, str(request.url), headers=request.headers.raw, content=request.read()
        )
        try:
            response = router.handler(forwarded)
        except httpx.ConnectError as exc:
            raise httpx2.ConnectError(str(exc), request=request) from exc
        return httpx2.Response(
            response.status_code, headers=response.headers.raw, content=response.content
        )

    return httpx2.Client(transport=httpx2.MockTransport(handler))
