import re

from firstline.safety.scrub import scrub
from firstline.store.runs import new_run_id

# A real uuid4().hex that scrub reads as pii:CARD (found by search); proves the old form was bad.
_KNOWN_BAD_HEX = "a1226082911041399a74c7e19e549db9"


def _ok(marker: str) -> bool:
    return scrub(marker, originals=frozenset(), allowed_hosts=frozenset()).ok


def test_run_id_is_26_lowercase_letters() -> None:
    assert re.fullmatch(r"[a-z]{26}", new_run_id())


def test_run_ids_unique_over_10000() -> None:
    assert len({new_run_id() for _ in range(10_000)}) == 10_000


def test_run_marker_never_trips_scrub() -> None:
    assert not _ok(f"firstline:run={_KNOWN_BAD_HEX}")
    assert all(_ok(f"firstline:run={new_run_id()}") for _ in range(20_000))
