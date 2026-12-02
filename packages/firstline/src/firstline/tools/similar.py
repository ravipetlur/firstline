"""TF-IDF similar-ticket search. Needs the optional `similar` extra (scikit-learn)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from firstline.case import Case
from firstline.safety.redact import RedactionError, Redactor

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SimilarHit:
    key: str
    title: str
    score: float


def _text(case: Case) -> str:
    return f"{case.title}\n{case.body}"


class SimilarIndex:
    """Only redacted copies of the corpus are kept; hits expose other tickets' keys and titles."""

    def __init__(self, cases: list[Case], vectorizer: Any = None, matrix: Any = None) -> None:
        self._cases = cases
        self._vectorizer = vectorizer
        self._matrix = matrix

    @classmethod
    def build(cls, cases: list[Case], *, redaction_secret: bytes) -> SimilarIndex:
        """Redact each case with its own Redactor, skip any that cannot be redacted, index."""
        redacted: list[Case] = []
        for case in cases:
            try:
                redacted.append(Redactor(case.key, redaction_secret).redact_case(case))
            except RedactionError as exc:
                log.warning("similar index: skipping %s: %s", case.key, type(exc).__name__)
        cases = redacted
        if not cases:
            return cls([])
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer
        except ImportError:
            return cls([])  # extra not installed: an index that returns []
        vectorizer: Any = TfidfVectorizer(stop_words="english", sublinear_tf=True)
        try:
            matrix: Any = vectorizer.fit_transform([_text(c) for c in cases])
        except ValueError:  # empty vocabulary
            return cls([])
        return cls(list(cases), vectorizer, matrix)

    def query(self, case: Case, *, k: int = 5, min_score: float = 0.2) -> list[SimilarHit]:
        if self._vectorizer is None or k <= 0:
            return []
        vec: Any = self._vectorizer.transform([_text(case)])
        scores: Any = (self._matrix @ vec.T).toarray().ravel()  # rows are L2-normalised
        ranked = sorted(
            (
                (float(scores[i]), i)
                for i, c in enumerate(self._cases)
                if c.key != case.key and float(scores[i]) >= min_score
            ),
            key=lambda t: (-t[0], t[1]),
        )
        return [
            SimilarHit(self._cases[i].key, self._cases[i].title, round(s, 4)) for s, i in ranked[:k]
        ]
