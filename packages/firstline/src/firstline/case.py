"""The Case model: a ticket as Firstline sees it, plus a content revision hash."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

from pydantic import BaseModel, Field, field_validator

RUN_MARKER_PREFIX = "firstline:run="
RUN_MARKER_RE = re.compile(r"^firstline:run=[A-Za-z0-9_-]+$")


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware (UTC)")
    return value


class Comment(BaseModel):
    id: str
    author_id: str
    body: str
    created: datetime
    internal: bool = False

    _aware = field_validator("created")(_require_aware)


class Case(BaseModel):
    source: str
    key: str
    title: str
    body: str
    status: str
    reporter_org: str | None = None
    fields: dict[str, str] = Field(default_factory=dict)
    comments: list[Comment] = Field(default_factory=lambda: list[Comment]())
    updated: datetime
    url: str | None = None

    _aware = field_validator("updated")(_require_aware)


def is_firstline_note(comment: Comment, bot_account_ids: frozenset[str]) -> bool:
    """A comment Firstline wrote: by a bot account, or internal and ending in a run marker."""
    if comment.author_id in bot_account_ids:
        return True
    if not comment.internal:
        return False
    lines = [ln for ln in comment.body.splitlines() if ln.strip()]
    return bool(lines) and RUN_MARKER_RE.fullmatch(lines[-1]) is not None


def case_revision(case: Case, *, bot_account_ids: frozenset[str]) -> str:
    """sha256 of human-visible content; ignores `updated`, bot and internal marker notes."""
    comments = [
        {
            "id": c.id,
            "author_id": c.author_id,
            "body": c.body,
            "created": c.created.isoformat(),
            "internal": c.internal,
        }
        for c in case.comments
        if not is_firstline_note(c, bot_account_ids)
    ]
    payload = {
        "title": case.title,
        "body": case.body,
        "status": case.status,
        "fields": case.fields,
        "comments": comments,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
