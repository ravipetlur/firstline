"""Build a `LogSummary` from a backend's `FetchResult`: buckets, message kinds, masked samples."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from firstline.connectors.logs.base import FetchResult, LogRecord, PreparedQuery
from firstline.ports.logs import ErrorKind, LogQueryError, LogSummary, TimeBucket
from firstline.safety.logmask import mask_sample, template_of

if TYPE_CHECKING:
    from firstline.safety.redact import Redactor


def _buckets(q: PreparedQuery, fetched: FetchResult) -> list[TimeBucket]:
    width = timedelta(seconds=q.bucket_seconds)
    count = (q.end - q.start) // width
    counts = [0] * count
    for moment, value in fetched.bucket_counts.items():
        index = (moment - q.start) // width
        if 0 <= index < count:
            counts[index] += value
    return [TimeBucket(start=q.start + width * i, count=c) for i, c in enumerate(counts)]


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _kinds(
    records: list[LogRecord], max_kinds: int
) -> tuple[list[ErrorKind], list[str], dict[str, LogRecord], int]:
    """Top kinds, their templates in order, the newest record per template, distinct count."""
    counts: Counter[str] = Counter()
    first: dict[str, datetime] = {}
    last: dict[str, datetime] = {}
    newest: dict[str, LogRecord] = {}
    for record in records:
        template = template_of(record.message)
        counts[template] += 1
        stamp = _utc(record.timestamp)
        if template not in first or stamp < first[template]:
            first[template] = stamp
        if template not in last or stamp >= last[template]:
            last[template] = stamp
            newest[template] = record
    ordered = sorted(counts, key=lambda t: (-counts[t], t))[:max_kinds]
    kinds = [
        ErrorKind(template=t, count=counts[t], first_seen=first[t], last_seen=last[t])
        for t in ordered
    ]
    return kinds, ordered, newest, len(counts)


def _samples(
    q: PreparedQuery, ordered: list[str], newest: dict[str, LogRecord], redactor: Redactor
) -> list[str]:
    samples: list[str] = []
    for template in ordered:
        if len(samples) >= q.samples:
            break
        masked = mask_sample(newest[template].message, redactor)
        if masked is not None:
            samples.append(masked)
    return samples


def build_summary(
    q: PreparedQuery,
    fetched: FetchResult,
    *,
    source: str,
    max_kinds: int,
    redactor: Redactor | None,
) -> LogSummary:
    if q.samples > 0 and redactor is None:
        raise LogQueryError(f"query {q.name!r}: samples are enabled but no redactor was given")
    buckets = _buckets(q, fetched)
    total = sum(b.count for b in buckets)
    kinds, ordered, newest, distinct = _kinds(fetched.records, max_kinds)
    samples = _samples(q, ordered, newest, redactor) if q.samples > 0 and redactor else []
    sampled = len(fetched.records)
    return LogSummary(
        query=q.name,
        source=source,
        start=q.start,
        end=q.end,
        errors_only=q.errors_only,
        bucket_seconds=q.bucket_seconds,
        total=total,
        buckets=buckets,
        error_kinds=kinds,
        distinct_kinds=distinct,
        sampled=sampled,
        truncated=fetched.truncated or sampled < total,
        samples=samples,
    )
