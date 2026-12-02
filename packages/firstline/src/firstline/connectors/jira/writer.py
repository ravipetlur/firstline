"""Jira note writer. Posts internal notes only: JSM `public: false` or restricted visibility.

This module defines the write method; only actions/writeback.py may call it.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from firstline.actions.models import Note
from firstline.config import JiraSourceConfig
from firstline.connectors.base import NoteCapability, PermanentError, VisibilityNotConfirmedError
from firstline.connectors.http import NotFoundError, write_client
from firstline.connectors.jira.reader import (
    MAX_PAGES,
    base_url,
    comment_from_json,
    is_internal,
    make_auth,
    validate_key,
)
from firstline.connectors.jira.render import render_adf, render_wiki

PAGE_SIZE = 100
log = logging.getLogger(__name__)


def _project(key: str) -> str:
    return key.rsplit("-", 1)[0]


class JiraNoteWriter:
    def __init__(self, cfg: JiraSourceConfig, *, client: httpx.Client | None = None) -> None:
        self._cfg = cfg
        self._client_cache = client
        self._jsm_projects: set[str] = set()

    @property
    def _client(self) -> httpx.Client:
        if self._client_cache is None:
            self._client_cache = write_client(base_url(self._cfg), make_auth(self._cfg))
        return self._client_cache

    def capability(self, key: str) -> NoteCapability:
        validate_key(key)
        project = _project(key)
        if project in self._jsm_projects:
            return NoteCapability.JSM_INTERNAL
        try:
            self._client.get(f"/rest/servicedeskapi/request/{key}")
        except NotFoundError:
            # A 404 is per issue (not every issue in a project is a request): never cached.
            return (
                NoteCapability.RESTRICTED_VISIBILITY
                if self._cfg.restricted_visibility
                else NoteCapability.UNSUPPORTED
            )
        self._jsm_projects.add(project)
        return NoteCapability.JSM_INTERNAL

    def post_internal_note(self, key: str, note: Note) -> str:
        cap = self.capability(key)
        if cap is NoteCapability.JSM_INTERNAL:
            resp = self._client.post(
                f"/rest/servicedeskapi/request/{key}/comment",
                json={"body": render_wiki(note), "public": False},
            )
            data: dict[str, Any] = resp.json()
            if data.get("public") is not False:
                log.error("public comment created on %s (id=%s)", key, data.get("id"))
                raise VisibilityNotConfirmedError(
                    f"{key}: public comment created (id={data.get('id')}); "
                    "response did not confirm public=false"
                )
            return str(data["id"])
        visibility = self._cfg.restricted_visibility
        if cap is NoteCapability.RESTRICTED_VISIBILITY and visibility is not None:
            resp = self._client.post(
                f"/rest/api/3/issue/{key}/comment",
                json={
                    "body": render_adf(note),
                    "visibility": {"type": visibility.type, "value": visibility.value},
                },
            )
            created: dict[str, Any] = resp.json()
            if not created.get("visibility"):
                log.error(
                    "comment on %s without confirmed visibility (id=%s)", key, created.get("id")
                )
                raise VisibilityNotConfirmedError(
                    f"{key}: comment created (id={created.get('id')}); "
                    "response did not confirm visibility"
                )
            return str(created["id"])
        raise PermanentError(f"{key}: UNSUPPORTED, no internal note path is available")

    def find_note_by_marker(self, key: str, marker: str) -> str | None:
        validate_key(key)
        bots = set(self._cfg.bot_account_ids)
        start = 0
        for _ in range(MAX_PAGES):
            data: dict[str, Any] = self._client.get(
                f"/rest/api/3/issue/{key}/comment",
                params={"startAt": start, "maxResults": PAGE_SIZE},
            ).json()
            comments: list[dict[str, Any]] = data.get("comments", [])
            for raw in comments:
                comment = comment_from_json(raw)
                if not (is_internal(raw) or comment.author_id in bots):
                    continue
                if marker in comment.body.splitlines():
                    return comment.id
            start += len(comments)
            if not comments or data.get("isLast") is True:
                return None
        raise PermanentError(f"{key}: comment listing exceeded {MAX_PAGES} pages")
