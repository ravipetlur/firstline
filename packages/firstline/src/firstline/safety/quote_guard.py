"""Detect verbatim copying of source text into model output."""

from __future__ import annotations

import string
import unicodedata


def _is_punct(ch: str) -> bool:
    return ch in string.punctuation or unicodedata.category(ch).startswith("P")


def _strip(word: str) -> str:
    start, end = 0, len(word)
    while start < end and _is_punct(word[start]):
        start += 1
    while end > start and _is_punct(word[end - 1]):
        end -= 1
    return word[start:end]


def _tokens(text: str) -> list[str]:
    toks = (_strip(w) for w in unicodedata.normalize("NFKC", text).lower().split())
    return [t for t in toks if t]


def quote_overlap(output: str, sources: list[str], *, n: int = 12) -> list[str]:
    """Distinct n-word shingles of `output`, in output order, found verbatim in any source."""
    out = _tokens(output)
    if n < 1 or len(out) < n:
        return []
    known: set[tuple[str, ...]] = set()
    for src in sources:
        toks = _tokens(src)
        known.update(tuple(toks[i : i + n]) for i in range(len(toks) - n + 1))
    hits: list[str] = []
    seen: set[tuple[str, ...]] = set()
    for i in range(len(out) - n + 1):
        sh = tuple(out[i : i + n])
        if sh in known and sh not in seen:
            seen.add(sh)
            hits.append(" ".join(sh))
    return hits
