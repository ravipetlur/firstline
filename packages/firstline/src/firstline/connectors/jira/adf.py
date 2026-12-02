"""Atlassian Document Format to plain text."""

from __future__ import annotations

from typing import Any

_INLINE_TYPES = {"text", "hardBreak", "mention", "emoji", "inlineCard", "status", "date"}
_INLINE_LEAVES = {"hardBreak"}


def _children(node: dict[str, Any]) -> list[dict[str, Any]]:
    content = node.get("content")
    if not isinstance(content, list):
        return []
    return [c for c in content if isinstance(c, dict)]  # pyright: ignore[reportUnknownVariableType]


def _inline(node: dict[str, Any]) -> str:
    kind = node.get("type")
    attrs: dict[str, Any] = node.get("attrs") or {}
    if kind == "text":
        return str(node.get("text", ""))
    if kind == "hardBreak":
        return "\n"
    if kind == "mention":
        name = str(attrs.get("text") or attrs.get("id") or "").lstrip("@")
        return f"@{name}"
    if kind == "emoji":
        return str(attrs.get("text") or attrs.get("shortName") or "")
    if kind in ("inlineCard", "status", "date"):
        return str(attrs.get("url") or attrs.get("text") or attrs.get("timestamp") or "")
    return "".join(_inline(c) for c in _children(node))


def _block(node: dict[str, Any]) -> str:
    kind = node.get("type")
    kids = _children(node)
    if kind in ("bulletList", "orderedList"):
        lines: list[str] = []
        for i, item in enumerate(kids, start=1):
            text = _block(item).replace("\n", "\n  ")
            lines.append(f"{i}. {text}" if kind == "orderedList" else f"- {text}")
        return "\n".join(lines)
    if kind == "rule":
        return "---"
    if kind == "blockquote":
        return "\n".join(f"> {ln}" for ln in _block({"content": kids}).splitlines())
    if kind in ("paragraph", "heading", "codeBlock") or kind in _INLINE_LEAVES:
        return _inline(node)
    if kids and all(c.get("type") in _INLINE_TYPES for c in kids):
        return _inline(node)
    return "\n".join(_block(c) for c in kids)


def adf_to_text(doc: dict[str, Any] | None) -> str:
    if not doc:
        return ""
    return _block(doc)
