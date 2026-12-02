"""Jinja filters: money, timers and `<time>` tags. Output that carries markup is escaped here."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from markupsafe import Markup, escape

from firstline.store.db import iso

_CENT = Decimal("0.01")
_TENTH_CENT = Decimal("0.0001")


def usd(value: Decimal | float | int | str | None, places: int | None = None) -> str:
    """`$0.84`: two decimals with thousands separators; four below one cent (`$0.0042`).

    `places` fixes the precision instead (`usd(x, places=4)` -> `$0.0100`), so a column of
    ledger-sized amounts reads uniformly.
    """
    try:
        amount = Decimal(str(value)) if value is not None else Decimal(0)
    except InvalidOperation:
        return str(value)
    if places is not None:
        return f"${amount.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP):,}"
    if amount != 0 and abs(amount) < _CENT:
        return f"${amount.quantize(_TENTH_CENT, rounding=ROUND_HALF_UP)}"
    return f"${amount.quantize(_CENT, rounding=ROUND_HALF_UP):,}"


def short_rev(value: str) -> str:
    """A long revision hash as `2ebc0b…5368` (first 6, last 4); short ones unchanged."""
    return value if len(value) <= 12 else f"{value[:6]}…{value[-4:]}"


def clock(seconds: float | int | None) -> str:
    """`m:ss` for a duration in seconds (minutes keep counting past 59)."""
    total = max(int(seconds or 0), 0)
    return f"{total // 60}:{total % 60:02d}"


def _parse(value: datetime | str) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def time_tag(value: datetime | str | None) -> Markup:
    """`<time datetime="…Z">14:02Z</time>` in UTC; the browser rewrites it to local time."""
    if value is None:
        return Markup("")
    moment = _parse(value)
    if moment is None:
        return escape(str(value))
    return Markup('<time datetime="{}">{}</time>').format(iso(moment), moment.strftime("%H:%MZ"))


def age(moment: datetime, now: datetime) -> str:
    """`just now`, `4m ago`, `3h ago`, `2d ago`."""
    seconds = max(int((now - moment).total_seconds()), 0)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def age_tag(value: datetime | str | None, now: datetime) -> Markup:
    """`<time datetime="…Z" data-age>4m ago</time>`; the browser keeps the age current."""
    if value is None:
        return Markup("")
    moment = _parse(value)
    if moment is None:
        return escape(str(value))
    return Markup('<time datetime="{}" data-age>{}</time>').format(iso(moment), age(moment, now))
