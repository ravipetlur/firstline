"""Activity feed timestamp rendering."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def render(ts: datetime, utc_offset_hours: int) -> str:
    local = ts.astimezone(timezone(timedelta(hours=utc_offset_hours)))
    return local.strftime("%Y-%m-%d %H:%M")
