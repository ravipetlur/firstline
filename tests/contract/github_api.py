"""Synthetic GitHub REST mock shared by connector, app and CLI tests (hand-written payloads)."""

from __future__ import annotations

from typing import Any

import httpx
import respx

from firstline.config import GitHubSourceConfig

API = "https://api.github.com"
REPO = "example-org/widget-api"
REPO2 = "example-org/widget-docs"


def _user(uid: int, login: str) -> dict[str, Any]:
    return {"id": uid, "login": login, "type": "User"}


def issues() -> dict[str, dict[str, Any]]:
    """Issue payloads keyed by case key (the PR is included: GitHub serves it as an issue)."""
    return {
        f"{REPO}#7": {
            "number": 7,
            "title": "Webhook deliveries retry forever",
            "body": "Deliveries to our endpoint keep retrying after a 200 response.",
            "state": "open",
            "user": _user(100201, "synthetic-reporter"),
            "labels": [{"id": 1, "name": "bug"}, {"id": 2, "name": "webhooks"}],
            "milestone": {"number": 3, "title": "v2.4"},
            "comments": 2,
            "created_at": "2026-11-28T10:00:00Z",
            "updated_at": "2026-11-30T14:05:00Z",
        },
        f"{REPO}#8": {
            "number": 8,
            "title": "Docs link is broken",
            "body": None,
            "state": "closed",
            "user": _user(100203, "synthetic-writer"),
            "labels": ["documentation"],
            "milestone": None,
            "comments": 1,
            "created_at": "2026-11-27T08:00:00Z",
            "updated_at": "2026-11-29T09:00:00Z",
        },
        f"{REPO}#9": {
            "number": 9,
            "title": "Fix retry loop",
            "body": "Pull request body.",
            "state": "open",
            "user": _user(100202, "synthetic-maintainer"),
            "labels": [],
            "milestone": None,
            "comments": 0,
            "pull_request": {"url": f"{API}/repos/{REPO}/pulls/9"},
            "created_at": "2026-11-30T15:00:00Z",
            "updated_at": "2026-11-30T16:00:00Z",
        },
        f"{REPO2}#3": {
            "number": 3,
            "title": "Add a quickstart page",
            "body": "A short quickstart would help new users.",
            "state": "open",
            "user": _user(100204, "synthetic-contributor"),
            "labels": [{"id": 5, "name": "docs"}],
            "milestone": None,
            "comments": 0,
            "created_at": "2026-12-01T07:00:00Z",
            "updated_at": "2026-12-01T08:00:00Z",
        },
    }


def comments() -> dict[str, list[dict[str, Any]]]:
    return {
        f"{REPO}#7": [
            {
                "id": 5001,
                "user": _user(100202, "synthetic-maintainer"),
                "body": "Can you share the delivery id?",
                "created_at": "2026-11-29T11:00:00Z",
                "updated_at": "2026-11-29T11:00:00Z",
            },
            {
                "id": 5002,
                "user": {"id": 900001, "login": "firstline-bot", "type": "Bot"},
                "body": "Triage note from the automation account.",
                "created_at": "2026-11-30T14:05:00Z",
                "updated_at": "2026-11-30T14:05:00Z",
            },
        ],
        f"{REPO}#8": [
            {
                "id": 5003,
                "user": None,
                "body": "Fixed in the latest docs build.",
                "created_at": "2026-11-29T09:00:00Z",
                "updated_at": "2026-11-29T09:00:00Z",
            }
        ],
        f"{REPO2}#3": [],
    }


def _page(request: httpx.Request, items: list[dict[str, Any]], page_size: int) -> httpx.Response:
    page = int(request.url.params.get("page", "1"))
    chunk = items[(page - 1) * page_size : page * page_size]
    headers: dict[str, str] = {}
    if page * page_size < len(items):
        url = request.url.copy_set_param("page", str(page + 1))
        headers["Link"] = f'<{url}>; rel="next"'
    return httpx.Response(200, json=chunk, headers=headers)


def make_router(*, push: bool = False, page_size: int = 100) -> respx.MockRouter:
    all_issues = issues()
    all_comments = comments()
    router = respx.mock(base_url=API, assert_all_called=False)

    def listing(request: httpx.Request, owner: str, repo: str) -> httpx.Response:
        prefix = f"{owner}/{repo}#"
        since = request.url.params.get("since", "")
        hits = sorted(
            (i for k, i in all_issues.items() if k.startswith(prefix) and i["updated_at"] >= since),
            key=lambda i: i["updated_at"],
        )
        return _page(request, hits, page_size)

    router.get(path__regex=r"/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/issues$", name="list").mock(
        side_effect=listing
    )

    def issue(request: httpx.Request, owner: str, repo: str, number: str) -> httpx.Response:
        found = all_issues.get(f"{owner}/{repo}#{number}")
        if found is None:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=found)

    router.get(
        path__regex=r"/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/issues/(?P<number>[0-9]+)$",
        name="issue",
    ).mock(side_effect=issue)

    def issue_comments(
        request: httpx.Request, owner: str, repo: str, number: str
    ) -> httpx.Response:
        key = f"{owner}/{repo}#{number}"
        if key not in all_issues:
            return httpx.Response(404, json={"message": "Not Found"})
        return _page(request, all_comments.get(key, []), page_size)

    router.get(
        path__regex=r"/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/issues/(?P<number>[0-9]+)/comments$",
        name="comments",
    ).mock(side_effect=issue_comments)

    def repo_info(request: httpx.Request, owner: str, repo: str) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "full_name": f"{owner}/{repo}",
                "permissions": {
                    "admin": False,
                    "maintain": False,
                    "push": push,
                    "triage": False,
                    "pull": True,
                },
            },
        )

    router.get(path__regex=r"/repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)$", name="repo").mock(
        side_effect=repo_info
    )
    return router


def make_cfg(**kw: object) -> GitHubSourceConfig:
    base: dict[str, object] = {
        "token": "env:GITHUB_TOKEN",
        "repos": [REPO, REPO2],
        "bot_account_ids": ["900001"],
    }
    base.update(kw)
    return GitHubSourceConfig.model_validate(base)
