"""Versioned prompts shipped as package data (`name@N` -> `name@N.md`)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from importlib import resources

_TAG_RE = re.compile(r"^[a-z][a-z0-9_-]*@[0-9]+$")


class PromptIntegrityError(Exception):
    """A prompt file does not match its LOCK.json entry (fail closed)."""


def _read_lock() -> dict[str, str]:
    raw = resources.files(__package__).joinpath("LOCK.json").read_text(encoding="utf-8")
    return {str(k): str(v) for k, v in json.loads(raw).items()}


@dataclass(frozen=True)
class Prompt:
    tag: str
    text: str
    sha256: str


def load(tag: str) -> Prompt:
    """Load a prompt by tag. The sha256 is over the file bytes, as recorded in LOCK.json."""
    if not _TAG_RE.fullmatch(tag):
        raise ValueError(f"invalid prompt tag {tag!r}; expected name@N")
    resource = resources.files(__package__).joinpath(f"{tag}.md")
    if not resource.is_file():
        raise ValueError(f"unknown prompt {tag!r}")
    data = resource.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    expected = _read_lock().get(f"{tag}.md")
    if expected is None or expected != sha:
        raise PromptIntegrityError(f"prompt {tag} does not match LOCK.json")
    return Prompt(tag=tag, text=data.decode("utf-8"), sha256=sha)
