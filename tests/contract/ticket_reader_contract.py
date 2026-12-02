"""Contract every TicketReader must satisfy; subclass and provide a `reader` fixture."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from firstline.case import Case
from firstline.connectors.base import PermanentError

LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)
FAR_FUTURE = datetime(2999, 1, 1, tzinfo=UTC)


class TicketReaderContract:
    __test__ = False

    @pytest.fixture
    def reader(self) -> Any:
        raise NotImplementedError("subclasses must provide a `reader` fixture")

    def test_poll_returns_keys_since(self, reader: Any) -> None:
        keys = reader.poll(LONG_AGO)
        assert keys and all(isinstance(k, str) for k in keys)
        assert reader.poll(FAR_FUTURE) == []
        newest = max(reader.get_case(k).updated for k in keys)
        assert reader.poll(newest)  # inclusive bound

    def test_get_case_roundtrip(self, reader: Any) -> None:
        key = reader.poll(LONG_AGO)[0]
        case = reader.get_case(key)
        assert case.key == key and case.source == reader.source
        assert case.updated.tzinfo is not None
        assert Case.model_validate_json(case.model_dump_json()) == case

    def test_unknown_key_raises_permanent_error(self, reader: Any) -> None:
        with pytest.raises(PermanentError):
            reader.get_case("DOES-NOT-EXIST-999")
