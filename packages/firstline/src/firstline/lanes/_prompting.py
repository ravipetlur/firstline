"""Shared helpers for building model input from a (redacted) case."""

from __future__ import annotations

import json

from firstline.case import Case

__all__ = ["render_case", "safe_json"]


def safe_json(value: object) -> str:
    """JSON for embedding ticket-derived text: `<`, `>` and `&` can never form markup."""
    text = json.dumps(value, indent=2, ensure_ascii=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_case(case: Case) -> str:
    comments = [
        {"author": c.author_id, "internal": c.internal, "body": c.body} for c in case.comments
    ]
    return safe_json(
        {
            "key": case.key,
            "title": case.title,
            "body": case.body,
            "status": case.status,
            "fields": case.fields,
            "comments": comments,
        }
    )
