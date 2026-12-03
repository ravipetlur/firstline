"""Re-export of `firstline.safety.paths`, where the pure path rules now live."""

from __future__ import annotations

from firstline.safety.paths import (
    DENY_SEGMENTS,
    glob_match,
    is_denied,
    is_included,
    normalize_path,
    validate_glob,
)

__all__ = [
    "DENY_SEGMENTS",
    "glob_match",
    "is_denied",
    "is_included",
    "normalize_path",
    "validate_glob",
]
