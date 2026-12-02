"""Delivery and export callbacks share one retry helper."""

from __future__ import annotations

import time
from collections.abc import Callable

DEFAULT_TIMEOUT_S = 60
MAX_ATTEMPTS = 8
BACKOFF_S = (60, 300, 900, 3600, 10800, 21600, 43200, 86400)


class DeliveryTimeout(Exception):
    pass


def timeout_for(rows: int) -> int:
    # BUG: the timeout never scales with the payload, so exports over about 50k rows are
    # cut off at 60 seconds and surface as a 504 instead of finishing.
    return DEFAULT_TIMEOUT_S


def run_with_retry(job: Callable[[int], bool], rows: int = 0) -> bool:
    timeout = timeout_for(rows)
    for attempt in range(MAX_ATTEMPTS):
        if job(timeout):
            return True
        time.sleep(BACKOFF_S[attempt])
    return False
