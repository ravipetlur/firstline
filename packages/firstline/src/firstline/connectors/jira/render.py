"""Render a Note as Jira wiki markup (JSM comments) or ADF (Jira comments).

Both renderings end with the run marker as its own, unescaped final line. Note text is split
into physical lines, and any body line that looks like a run marker is neutralised so that only
the real final line can match.
"""

from __future__ import annotations

import re
from typing import Any

from firstline.actions.models import Note
from firstline.case import RUN_MARKER_RE

_ZWSP = "\u200b"
# The backslash is part of the set, so a literal backslash can never cancel an escape.
_INLINE_SPECIAL = re.compile(r"([\\{}\[\]|*_!~^+?\-])")
_LINE_START_SPECIAL = re.compile(r"^(#|bq\.|h[1-6]\.)")


def _physical_lines(text: str) -> list[str]:
    lines = text.splitlines() or [""]
    return [_ZWSP + ln if RUN_MARKER_RE.fullmatch(ln.strip()) else ln for ln in lines]


def _single_line(text: str) -> str:
    return _physical_lines(" ".join(text.splitlines()))[0]


def _escape_wiki(line: str) -> str:
    escaped = _INLINE_SPECIAL.sub(r"\\\1", line)
    if _LINE_START_SPECIAL.match(escaped):
        escaped = _ZWSP + escaped
    return escaped


def render_wiki(note: Note) -> str:
    out: list[str] = [f"*{_escape_wiki(_single_line(note.title))}*"]
    for section in note.sections:
        out.append("")
        out.append(f"*{_escape_wiki(_single_line(section.heading))}*")
        for line in section.lines:
            out.extend(_escape_wiki(ln) for ln in _physical_lines(line))
    out.append("")
    out.append(note.marker)
    return "\n".join(out)


def _paragraph(text: str, *, strong: bool = False) -> dict[str, Any]:
    if not text:
        return {"type": "paragraph", "content": []}
    node: dict[str, Any] = {"type": "text", "text": text}
    if strong:
        node["marks"] = [{"type": "strong"}]
    return {"type": "paragraph", "content": [node]}


def render_adf(note: Note) -> dict[str, Any]:
    title = _single_line(note.title)
    content: list[dict[str, Any]] = [
        {
            "type": "heading",
            "attrs": {"level": 3},
            "content": [{"type": "text", "text": title}] if title else [],
        }
    ]
    for section in note.sections:
        content.append(_paragraph(_single_line(section.heading), strong=True))
        for line in section.lines:
            content.extend(_paragraph(ln) for ln in _physical_lines(line))
    content.append(_paragraph(note.marker))
    return {"type": "doc", "version": 1, "content": content}
