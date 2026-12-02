"""Synthetic Jira Cloud mock shared by the connector tests (hand-written payloads only)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import respx

from firstline.config import JiraSourceConfig

SITE = "https://example-support.atlassian.net"
PAYLOADS = Path(__file__).parent / "payloads"
JSM_KEYS = {"ACME-101", "ACME-102"}


def load(name: str) -> dict[str, Any]:
    return json.loads((PAYLOADS / name).read_text(encoding="utf-8"))


def issues() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for f in sorted(PAYLOADS.glob("issue_*.json")):
        raw = json.loads(f.read_text(encoding="utf-8"))
        out[raw["key"]] = raw
    return out


def zone_minute(updated: str, tz: str) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    dt = datetime.strptime(updated, "%Y-%m-%dT%H:%M:%S.%f%z")
    return dt.astimezone(ZoneInfo(tz)).strftime("%Y/%m/%d %H:%M")


def make_router(*, tz: str | None = "America/New_York") -> respx.MockRouter:
    all_issues = issues()
    router = respx.mock(base_url=SITE, assert_all_called=False)

    myself = load("myself.json")
    if tz is None:
        myself.pop("timeZone")
    router.get("/rest/api/3/myself", name="myself").respond(200, json=myself)

    def search(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        m = re.search(r'updated >= "([^"]+)"', body["jql"])
        assert m, body["jql"]
        zone = tz or "UTC"
        hits = sorted(
            (i for i in all_issues.values() if zone_minute(i["fields"]["updated"], zone) >= m[1]),
            key=lambda i: i["fields"]["updated"],
        )
        return httpx.Response(
            200, json={"issues": [{"id": i["id"], "key": i["key"]} for i in hits]}
        )

    router.post("/rest/api/3/search/jql", name="search").mock(side_effect=search)

    def issue(request: httpx.Request, key: str) -> httpx.Response:
        if key not in all_issues:
            return httpx.Response(404, json={"errorMessages": ["Issue does not exist"]})
        return httpx.Response(200, json=all_issues[key])

    router.get(path__regex=r"/rest/api/3/issue/(?P<key>[A-Za-z0-9-]+)$", name="issue").mock(
        side_effect=issue
    )

    def comments(request: httpx.Request, key: str) -> httpx.Response:
        if key not in all_issues:
            return httpx.Response(404, json={"errorMessages": ["Issue does not exist"]})
        cs = all_issues[key]["fields"]["comment"]["comments"]
        start = int(request.url.params.get("startAt", "0"))
        size = int(request.url.params.get("maxResults", "100"))
        page = cs[start : start + size]
        return httpx.Response(
            200, json={"startAt": start, "maxResults": size, "total": len(cs), "comments": page}
        )

    router.get(
        path__regex=r"/rest/api/3/issue/(?P<key>[A-Za-z0-9-]+)/comment$", name="comments"
    ).mock(side_effect=comments)

    def request_lookup(request: httpx.Request, key: str) -> httpx.Response:
        if key in JSM_KEYS:
            return httpx.Response(200, json={"issueKey": key, "requestTypeId": "11"})
        return httpx.Response(404, json={"errorMessage": "not a service request"})

    router.get(
        path__regex=r"/rest/servicedeskapi/request/(?P<key>[A-Za-z0-9-]+)$", name="jsm"
    ).mock(side_effect=request_lookup)
    return router


def make_cfg(**kw: object) -> JiraSourceConfig:
    base: dict[str, object] = {
        "site": SITE,
        "email": "firstline-bot@acme.example",
        "token": "env:JIRA_TOKEN",
        "projects": ["ACME", "PLAIN"],
        "bot_account_ids": ["acc-bot-1"],
    }
    base.update(kw)
    return JiraSourceConfig.model_validate(base)
