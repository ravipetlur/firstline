import pytest
from hypothesis import given
from hypothesis import strategies as st

from firstline.eval.wilson import wilson_lower_bound


@pytest.mark.parametrize(
    ("successes", "total", "expected"),
    [
        (0, 0, 0.0),
        (1, 1, 0.2065),
        (10, 10, 0.7225),
        (94, 100, 0.8752),
        (199, 212, 0.8979),
        (0, 10, 0.0),
        (35, 35, 0.9011),
        (34, 34, 0.8985),
        (45, 50, 0.7864),
        (8, 10, 0.4902),
    ],
)
def test_known_values(successes: int, total: int, expected: float) -> None:
    assert wilson_lower_bound(successes, total) == pytest.approx(expected, abs=1e-4)


@pytest.mark.parametrize(("successes", "total"), [(-1, 5), (6, 5), (1, 0)])
def test_rejects_bad_counts(successes: int, total: int) -> None:
    with pytest.raises(ValueError):
        wilson_lower_bound(successes, total)


@given(st.integers(0, 500).flatmap(lambda n: st.tuples(st.integers(0, n), st.just(n))))
def test_monotone_in_successes_and_below_point_estimate(pair: tuple[int, int]) -> None:
    s, n = pair
    lb = wilson_lower_bound(s, n)
    if n:
        assert lb <= s / n + 1e-12
    if s < n:
        assert lb <= wilson_lower_bound(s + 1, n)
