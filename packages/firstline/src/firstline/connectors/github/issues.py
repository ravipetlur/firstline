"""Read-only GitHub Issues reader (GitHub.com or GitHub Enterprise Server REST API)."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from firstline.case import Case, Comment
from firstline.clock import utcnow
from firstline.config import GITHUB_REPO_RE, GitHubSourceConfig
from firstline.connectors.base import PermanentError
from firstline.connectors.http import RateLimitedError, read_only_client

SOURCE = "github"
PER_PAGE = 100
MAX_PAGES = 100
MAX_COMMENT_PAGES = 30
API_VERSION = "2022-11-28"
MAX_RATE_LIMIT_WAIT_S = 86400.0
SECONDARY_LIMIT_WAIT_S = 60.0
_ISSUE_NUMBER = re.compile(r"[1-9][0-9]{0,9}")
_MOVED = re.compile(r"unexpected redirect (301|302|307|308):")
_log = logging.getLogger(__name__)


def parse_github_time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


class GitHubRateLimitedError(RateLimitedError):
    """GitHub throttled the request; `reset_at` is when the limit lifts, if it said."""

    def __init__(
        self, message: str, retry_after: float | None = None, reset_at: datetime | None = None
    ) -> None:
        super().__init__(message, retry_after)
        self.reset_at = reset_at


def _float_header(response: httpx.Response, name: str) -> float | None:
    try:
        value = float(response.headers[name])
    except (KeyError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _body_mentions_rate_limit(response: httpx.Response) -> bool:
    try:
        response.read()
        return "rate limit" in response.text.casefold()
    except (httpx.HTTPError, UnicodeDecodeError):
        return False


def _rate_limit_hook(clock: Callable[[], datetime]) -> Callable[[httpx.Response], None]:
    def hook(response: httpx.Response) -> None:
        if response.status_code not in (403, 429):
            return
        exhausted = response.headers.get("x-ratelimit-remaining") == "0"
        wait = _float_header(response, "retry-after")
        if wait is not None:
            wait = min(max(0.0, wait), MAX_RATE_LIMIT_WAIT_S)
        now = clock()
        where = f"{response.request.method} {response.request.url.path}"
        if not (exhausted or wait is not None):
            if response.status_code == 403 and _body_mentions_rate_limit(response):
                raise GitHubRateLimitedError(
                    f"github rate limited: {where}",
                    SECONDARY_LIMIT_WAIT_S,
                    now + timedelta(seconds=SECONDARY_LIMIT_WAIT_S),
                )
            return  # a plain 403 is a permission error; a bare 429 is the shared hook's
        reset_at: datetime | None = None
        reset = _float_header(response, "x-ratelimit-reset") if exhausted else None
        if reset is not None:
            try:
                reset_at = datetime.fromtimestamp(reset, UTC)
            except (OverflowError, OSError, ValueError):
                reset_at = None
        if reset_at is None and wait is not None:
            reset_at = now + timedelta(seconds=wait)
        if wait is None and reset_at is not None:
            wait = min(max(0.0, (reset_at - now).total_seconds()), MAX_RATE_LIMIT_WAIT_S)
        raise GitHubRateLimitedError(f"github rate limited: {where}", wait, reset_at)

    return hook


def rate_limit_hook(
    clock: Callable[[], datetime] = utcnow,
) -> Callable[[httpx.Response], None]:
    """The response hook that turns GitHub throttling into `GitHubRateLimitedError`."""
    return _rate_limit_hook(clock)


class BearerAuth(httpx.Auth):
    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


def github_client(
    cfg: GitHubSourceConfig, *, clock: Callable[[], datetime] = utcnow
) -> httpx.Client:
    """A GET-only client for the configured API; `clock` is for the rate-limit hook."""
    client = read_only_client(
        str(cfg.api_url).rstrip("/"),
        BearerAuth(cfg.token.resolve("github token")),
        allowed_post_paths=frozenset(),
    )
    client.headers.update(
        {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION}
    )
    client.event_hooks = {
        "request": client.event_hooks["request"],
        "response": [_rate_limit_hook(clock), *client.event_hooks["response"]],
    }
    return client


def _label_name(label: Any) -> str:
    if isinstance(label, dict):
        return str(label.get("name") or "")  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    return str(label)


def _user_id(raw: dict[str, Any]) -> str:
    user: dict[str, Any] = raw.get("user") or {}
    return str(user["id"]) if user.get("id") is not None else ""


class GitHubIssuesReader:
    source = SOURCE

    def __init__(
        self,
        cfg: GitHubSourceConfig,
        *,
        client: httpx.Client | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._cfg = cfg
        self._clock = clock
        self._client_cache: httpx.Client | None = client
        self._repos = {repo.casefold(): repo for repo in cfg.repos}
        self._web = str(cfg.web_url).rstrip("/")

    @property
    def _client(self) -> httpx.Client:
        if self._client_cache is None:
            self._client_cache = github_client(self._cfg, clock=self._clock)
        return self._client_cache

    def _configured_repo(self, repo: str) -> str:
        if not GITHUB_REPO_RE.fullmatch(repo) or repo.casefold() not in self._repos:
            raise PermanentError(f"github repo is not configured: {repo!r}")
        return self._repos[repo.casefold()]

    def _parse_key(self, key: str) -> tuple[str, int]:
        repo, sep, num = key.rpartition("#")
        if not sep or not _ISSUE_NUMBER.fullmatch(num):
            raise PermanentError(f"invalid GitHub issue key: {key!r}")
        return self._configured_repo(repo), int(num)

    def _pages(
        self, path: str, params: dict[str, str], *, cap: int, what: str
    ) -> list[dict[str, Any]]:
        """GET `path` page by page (by number, never by a URL from a response)."""
        items: list[dict[str, Any]] = []
        for page in range(1, cap + 1):
            response = self._client.get(path, params={**params, "per_page": PER_PAGE, "page": page})
            chunk: Any = response.json()
            if not isinstance(chunk, list):
                raise PermanentError(f"github {path} returned JSON that is not a list")
            items.extend(chunk)  # pyright: ignore[reportUnknownArgumentType]
            if "next" not in response.links:
                return items
        raise PermanentError(f"github {what} exceeded {cap} pages")

    def _get_object(self, path: str) -> dict[str, Any]:
        data: Any = self._client.get(path).json()
        if not isinstance(data, dict):
            raise PermanentError(f"github {path} returned JSON that is not an object")
        return data  # pyright: ignore[reportUnknownVariableType]

    def poll(self, since: datetime) -> list[str]:
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware")
        stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        found: list[tuple[datetime, str]] = []
        failures: list[PermanentError] = []
        for repo in self._cfg.repos:
            params = {"state": "all", "sort": "updated", "direction": "asc", "since": stamp}
            try:
                items = self._pages(
                    f"/repos/{repo}/issues", params, cap=MAX_PAGES, what="issue list"
                )
            except PermanentError as exc:  # a RetryableError propagates: the cursor must not move
                _log.warning("github repo %s skipped: %s: %s", repo, type(exc).__name__, exc)
                failures.append(exc)
                continue
            for item in items:
                try:
                    if "pull_request" in item:
                        continue
                    number = item["number"]
                    if isinstance(number, bool) or not isinstance(number, int):
                        raise TypeError("number")
                    found.append((parse_github_time(str(item["updated_at"])), f"{repo}#{number}"))
                except (KeyError, TypeError, ValueError):
                    _log.warning("github repo %s: skipped a malformed issue list item", repo)
        if failures and len(failures) == len(self._cfg.repos):
            raise failures[0]
        keys: list[str] = []
        seen: set[str] = set()
        for _, key in sorted(found):
            if key not in seen:
                seen.add(key)
                keys.append(key)
        return keys

    def get_case(self, key: str) -> Case:
        repo, number = self._parse_key(key)
        try:
            return self._build_case(repo, number)
        except (KeyError, TypeError, ValueError) as exc:
            raise PermanentError(
                f"github {repo}#{number} has a malformed payload: {exc!r}"
            ) from exc

    def _build_case(self, repo: str, number: int) -> Case:
        data = self._get_object(f"/repos/{repo}/issues/{number}")
        if "pull_request" in data:
            raise PermanentError(f"{repo}#{number} is a pull request, not an issue")
        raw_comments: list[dict[str, Any]] = []
        if data.get("comments"):
            raw_comments = self._pages(
                f"/repos/{repo}/issues/{number}/comments",
                {},
                cap=MAX_COMMENT_PAGES,
                what="comment list",
            )
        fields: dict[str, str] = {}
        labels = ",".join(name for name in map(_label_name, data.get("labels") or []) if name)
        if labels:
            fields["labels"] = labels
        milestone: dict[str, Any] = data.get("milestone") or {}
        if milestone.get("title"):
            fields["milestone"] = str(milestone["title"])
        if reporter := _user_id(data):
            fields["reporter"] = reporter
        return Case(
            source=self.source,
            key=f"{repo}#{number}",
            title=str(data.get("title") or ""),
            body=str(data.get("body") or ""),
            status=str(data.get("state") or ""),
            fields=fields,
            comments=[
                Comment(
                    id=str(c["id"]),
                    author_id=_user_id(c),
                    body=str(c.get("body") or ""),
                    created=parse_github_time(str(c["created_at"])),
                    internal=False,
                )
                for c in raw_comments
            ],
            updated=parse_github_time(str(data["updated_at"])),
            url=f"{self._web}/{repo}/issues/{number}",
        )

    def repo_permissions(self, repo: str) -> dict[str, bool]:
        name = self._configured_repo(repo)
        try:
            data = self._get_object(f"/repos/{name}")
        except PermanentError as exc:
            if _MOVED.match(str(exc)):
                raise PermanentError(
                    f"{name}: moved (renamed or transferred?); update repos in the config"
                ) from exc
            raise
        perms: dict[str, Any] = data.get("permissions") or {}
        return {str(k): bool(v) for k, v in perms.items()}
