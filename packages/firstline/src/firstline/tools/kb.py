"""Markdown knowledge base: keyword-overlap search over a directory of `.md` articles."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

__all__ = ["KBHit", "MarkdownKB"]

SNIPPET_MAX = 240
MAX_FILE_BYTES = 64 * 1024
log = logging.getLogger(__name__)
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an and are as at be but by can for from has have how i in is it my not of on or our "
    "so that the their this to was we what when why with you your cannot does do".split()
)


@dataclass(frozen=True)
class KBHit:
    path: str
    title: str
    snippet: str


@dataclass(frozen=True)
class _Article:
    path: str
    title: str
    snippet: str
    title_words: frozenset[str]
    body_words: frozenset[str]


def _words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) > 2 and w not in _STOP}


def _parse(path: str, text: str) -> _Article:
    title = path
    body: list[str] = []
    for line in text.splitlines():
        if title == path and line.startswith("# "):
            title = line[2:].strip() or path
        elif not line.startswith("#"):
            body.append(line)
    plain = " ".join(" ".join(body).split())
    return _Article(
        path=path,
        title=title,
        snippet=plain[:SNIPPET_MAX],
        title_words=frozenset(_words(title)),
        body_words=frozenset(_words(plain)),
    )


class MarkdownKB:
    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _articles(self) -> list[_Article]:
        if not self._root.is_dir():
            return []
        root = self._root.resolve()
        out: list[_Article] = []
        for file in sorted(self._root.rglob("*.md")):
            try:
                real = file.resolve()
                if not real.is_relative_to(root) or not real.is_file():
                    log.warning("kb: skipping %r (outside kb root or not a file)", str(file))
                    continue
                with real.open("rb") as fh:
                    data = fh.read(MAX_FILE_BYTES)
            except (OSError, RuntimeError) as exc:  # RuntimeError: symlink loop (Python 3.12)
                log.warning("kb: skipping unreadable %r: %s", str(file), type(exc).__name__)
                continue
            text = data.decode("utf-8", errors="replace")
            out.append(_parse(file.relative_to(self._root).as_posix(), text))
        return out

    def search(self, query: str, *, k: int = 3) -> list[KBHit]:
        q = _words(query)
        scored: list[tuple[int, str, _Article]] = []
        for art in self._articles():
            # a title match counts double: titles name the topic, bodies mention it in passing
            score = 2 * len(q & art.title_words) + len(q & art.body_words)
            if score > 0:
                scored.append((score, art.path, art))
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [KBHit(a.path, a.title, a.snippet) for _, _, a in scored[:k]]
