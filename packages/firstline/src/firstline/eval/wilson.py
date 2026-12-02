"""Wilson score interval lower bound for a binomial proportion."""

from __future__ import annotations

from math import sqrt

Z_95 = 1.959963984540054


def wilson_lower_bound(successes: int, total: int, *, z: float = Z_95) -> float:
    """Lower end of the Wilson score interval; 0.0 when there are no observations."""
    if not 0 <= successes <= total:
        raise ValueError(f"need 0 <= successes <= total, got {successes}/{total}")
    if total == 0:
        return 0.0
    p = successes / total
    z2 = z * z
    centre = p + z2 / (2 * total)
    margin = z * sqrt(p * (1 - p) / total + z2 / (4 * total * total))
    return max(0.0, (centre - margin) / (1 + z2 / total))
