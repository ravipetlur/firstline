"""Read-only Jira Cloud reader."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from firstline.case import Case, Comment
from firstline.config import JiraSourceConfig
from firstline.connectors.base import PermanentError
from firstline.connectors.http import read_only_client
from firstline.connectors.jira.adf import adf_to_text

SEARCH_PATH = "/rest/api/3/search/jql"
ISSUE_FIELDS = "summary,description,status,updated,comment,labels,priority,reporter"
MAX_PAGES = 1000
_ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]*-\d+")
_PROJECT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def validate_key(key: str) -> str:
    if not _ISSUE_KEY.fullmatch(key):
        raise PermanentError(f"invalid Jira issue key: {key!r}")
    return key


def parse_jira_time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def text_of(body: Any) -> str:
    if isinstance(body, dict):
        return adf_to_text(body)  # pyright: ignore[reportUnknownArgumentType]
    return body if isinstance(body, str) else ""


def is_internal(raw: dict[str, Any]) -> bool:
    return raw.get("jsdPublic") is False or bool(raw.get("visibility"))


def comment_from_json(raw: dict[str, Any]) -> Comment:
    author: dict[str, Any] = raw.get("author") or {}
    return Comment(
        id=str(raw["id"]),
        author_id=str(author.get("accountId", "")),
        body=text_of(raw.get("body")),
        created=parse_jira_time(str(raw["created"])),
        internal=is_internal(raw),
    )


def make_auth(cfg: JiraSourceConfig) -> httpx.BasicAuth:
    return httpx.BasicAuth(cfg.email, cfg.token.resolve("jira token"))


def base_url(cfg: JiraSourceConfig) -> str:
    return str(cfg.site).rstrip("/")


class JiraReader:
    source = "jira"

    def __init__(self, cfg: JiraSourceConfig, *, client: httpx.Client | None = None) -> None:
        for project in cfg.projects:
            if not _PROJECT_KEY.fullmatch(project):
                raise ValueError(f"invalid Jira project key: {project!r}")
        self._cfg = cfg
        self._client_cache: httpx.Client | None = client
        self._tz: ZoneInfo | None = None

    @property
    def _client(self) -> httpx.Client:
        if self._client_cache is None:
            self._client_cache = read_only_client(
                base_url(self._cfg),
                make_auth(self._cfg),
                allowed_post_paths=frozenset({SEARCH_PATH}),
            )
        return self._client_cache

    def _zone(self) -> ZoneInfo:
        if self._tz is None:
            name = self._client.get("/rest/api/3/myself").json().get("timeZone")
            try:
                self._tz = ZoneInfo(name) if name else ZoneInfo("UTC")
            except (ZoneInfoNotFoundError, ValueError):
                self._tz = ZoneInfo("UTC")
        return self._tz

    def poll(self, since: datetime) -> list[str]:
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware")
        stamp = since.astimezone(self._zone()).strftime("%Y/%m/%d %H:%M")
        jql = (
            f"project in ({', '.join(self._cfg.projects)}) "
            f'AND updated >= "{stamp}" ORDER BY updated ASC'
        )
        keys: list[str] = []
        token: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            payload: dict[str, Any] = {"jql": jql, "fields": ["updated"], "maxResults": 100}
            if token:
                payload["nextPageToken"] = token
            data = self._client.post(SEARCH_PATH, json=payload).json()
            keys.extend(str(i["key"]) for i in data.get("issues", []))
            token = data.get("nextPageToken")
            if not token:
                return keys
            if token in seen:
                raise PermanentError("jira search returned a repeated nextPageToken")
            seen.add(token)
        raise PermanentError(f"jira search exceeded {MAX_PAGES} pages")

    def get_case(self, key: str) -> Case:
        validate_key(key)
        data = self._client.get(f"/rest/api/3/issue/{key}", params={"fields": ISSUE_FIELDS}).json()
        f: dict[str, Any] = data["fields"]
        status: dict[str, Any] = f.get("status") or {}
        fields: dict[str, str] = {}
        if f.get("labels"):
            fields["labels"] = ",".join(str(x) for x in f["labels"])
        if f.get("priority"):
            fields["priority"] = str(f["priority"]["name"])
        if f.get("reporter"):
            fields["reporter"] = str(f["reporter"].get("accountId", ""))
        comment_block: dict[str, Any] = f.get("comment") or {}
        raw_comments: list[dict[str, Any]] = comment_block.get("comments") or []
        return Case(
            source=self.source,
            key=str(data["key"]),
            title=str(f.get("summary", "")),
            body=text_of(f.get("description")),
            status=str(status.get("name", "")),
            fields=fields,
            comments=[comment_from_json(c) for c in raw_comments],
            updated=parse_jira_time(str(f["updated"])),
            url=f"{base_url(self._cfg)}/browse/{key}",
        )
