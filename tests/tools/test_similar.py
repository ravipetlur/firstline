from __future__ import annotations

import sys
from datetime import UTC, datetime

import pytest

from firstline.case import Case
from firstline.tools.similar import SimilarIndex

T0 = datetime(2026, 1, 1, tzinfo=UTC)
SECRET = b"test-secret"


def make_case(key: str, title: str, body: str) -> Case:
    return Case(source="fake", key=key, title=title, body=body, status="open", updated=T0)


CORPUS = [
    make_case("A-1", "Password reset email never arrives", "The reset email is not delivered"),
    make_case("A-2", "Reset email not arriving", "Password reset email never shows up in inbox"),
    make_case("A-3", "Invoice shows wrong tax amount", "Our invoice total has an incorrect tax"),
    make_case("A-4", "Export to CSV fails", "Clicking export gives a 500 error on the report page"),
]


def test_similar_excludes_self_and_respects_min_score() -> None:
    idx = SimilarIndex.build(CORPUS, redaction_secret=SECRET)
    hits = idx.query(CORPUS[0])
    assert [h.key for h in hits] == ["A-2"]
    assert hits[0].title == "Reset email not arriving"
    assert 0.2 <= hits[0].score <= 1.0
    assert idx.query(CORPUS[0], min_score=0.99) == []
    assert idx.query(CORPUS[2]) == []  # nothing close enough


def test_similar_respects_k_and_orders_by_score() -> None:
    idx = SimilarIndex.build(CORPUS, redaction_secret=SECRET)
    hits = idx.query(CORPUS[0], k=3, min_score=0.0)
    assert len(hits) == 3
    assert hits[0].key == "A-2"
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)
    assert len(idx.query(CORPUS[0], k=1, min_score=0.0)) == 1
    assert all(h.key != "A-1" for h in hits)


def test_similar_query_for_unseen_case() -> None:
    idx = SimilarIndex.build(CORPUS, redaction_secret=SECRET)
    new = make_case("B-9", "Reset email never arrives", "password reset email not delivered")
    assert idx.query(new)[0].key in {"A-1", "A-2"}


def test_similar_empty_corpus() -> None:
    assert SimilarIndex.build([], redaction_secret=SECRET).query(CORPUS[0]) == []


def test_similar_without_sklearn_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [m for m in sys.modules if m == "sklearn" or m.startswith("sklearn.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "sklearn", None)  # makes `import sklearn...` raise ImportError
    idx = SimilarIndex.build(CORPUS, redaction_secret=SECRET)
    assert idx.query(CORPUS[0], min_score=0.0) == []


PII_CORPUS = [
    make_case(
        "P-1",
        "Dashboard crash for jane.doe@acme.example key AKIAIOSFODNN7EXAMPLE",
        "The dashboard crashes with an error on load for jane.doe@acme.example",
    ),
    make_case("P-2", "Dashboard crash on load", "The dashboard crashes with an error on load"),
]


def test_corpus_is_redacted_before_indexing() -> None:
    idx = SimilarIndex.build(PII_CORPUS, redaction_secret=SECRET)
    hits = idx.query(PII_CORPUS[1], min_score=0.0)
    assert [h.key for h in hits] == ["P-1"]
    title = hits[0].title
    assert "jane.doe@acme.example" not in title and "AKIAIOSFODNN7EXAMPLE" not in title
    assert "Dashboard crash for" in title
    assert "jane.doe" not in repr(hits)


def test_case_failing_redaction_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    from firstline.safety.redact import RedactionError, Redactor

    real = Redactor.redact_case

    def flaky(self: Redactor, case: Case) -> Case:
        if case.key == "A-2":
            raise RedactionError("too long")
        return real(self, case)

    monkeypatch.setattr(Redactor, "redact_case", flaky)
    idx = SimilarIndex.build(CORPUS, redaction_secret=SECRET)
    assert "A-2" not in [h.key for h in idx.query(CORPUS[0], min_score=0.0, k=10)]
    assert "A-4" in [h.key for h in idx.query(CORPUS[0], min_score=0.0, k=10)]
