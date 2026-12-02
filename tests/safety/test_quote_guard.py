from firstline.safety.quote_guard import quote_overlap

SOURCE = (
    "The quick brown fox jumps over the lazy dog while the customer waits "
    "patiently for a reply from support."
)


def test_quote_overlap_detects_copied_span() -> None:
    out = "Summary: the QUICK brown fox jumps over the lazy dog while the customer waits, ok."
    hits = quote_overlap(out, [SOURCE], n=12)
    assert hits
    assert all(len(h.split()) == 12 for h in hits)
    assert hits[0].startswith("the quick brown fox")
    assert len(hits) == len(set(hits))


def test_quote_overlap_ignores_short_common_phrases() -> None:
    assert quote_overlap("the quick brown fox jumps happily", [SOURCE], n=12) == []
    assert quote_overlap("", [SOURCE]) == []
    assert quote_overlap("one two three", [SOURCE], n=12) == []
    assert quote_overlap("anything", [], n=3) == []


def test_quote_overlap_whitespace_and_punctuation_normalized() -> None:
    hits = quote_overlap("The   quick,\nbrown fox!  jumps", [SOURCE], n=4)
    assert hits == ["the quick brown fox", "quick brown fox jumps"]


def test_quote_overlap_strips_unicode_punctuation() -> None:
    hits = quote_overlap("\u201cThe quick\u201d, brown fox\u2026 jumps", [SOURCE], n=4)
    assert hits == ["the quick brown fox", "quick brown fox jumps"]
