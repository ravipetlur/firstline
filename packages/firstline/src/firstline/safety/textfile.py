"""Binary detection, decoding and line splitting for code files."""

from __future__ import annotations


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8000]


def decode(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    return text.removeprefix("\ufeff")


def split_lines(text: str) -> list[str]:
    if not text:
        return []
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return [line.removesuffix("\r") for line in lines]
