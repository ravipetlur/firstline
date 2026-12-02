"""Intake: poll a ticket source and enqueue one job per ticket revision."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from firstline.case import case_revision
from firstline.clock import utcnow
from firstline.connectors.base import PermanentError, TicketReader
from firstline.store import JobQueue, SettingsStore

log = logging.getLogger(__name__)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ACTOR = "intake"
DEFAULT_INITIAL_LOOKBACK = timedelta(hours=24)


class Intake:
    def __init__(
        self,
        reader: TicketReader,
        queue: JobQueue,
        settings: SettingsStore,
        *,
        bot_account_ids: frozenset[str],
        overlap: timedelta = timedelta(minutes=5),
        initial_lookback: timedelta | None = DEFAULT_INITIAL_LOOKBACK,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._reader = reader
        self._queue = queue
        self._settings = settings
        self._bots = bot_account_ids
        self._overlap = overlap
        self._initial_lookback = initial_lookback
        self._clock = clock

    @property
    def _cursor_key(self) -> str:
        return f"intake.cursor.{self._reader.source}"

    def _cursor(self) -> datetime | None:
        raw = self._settings.get(self._cursor_key)
        return None if raw is None else datetime.fromisoformat(raw).astimezone(UTC)

    def poll_once(self) -> int:
        """Enqueue every new ticket revision since the cursor; return how many were new.

        Polls from `cursor - overlap` so a late-arriving update is not missed; duplicates are
        ignored by the queue. The cursor only moves after the whole batch is enqueued, so a
        transient reader error re-polls the same window next time. It never moves backwards
        and never past the clock (a future-dated ticket must not stall intake).

        With no stored cursor the first poll starts at `now - initial_lookback` (zero means
        "from now"), so connecting to a busy project does not process its whole history.
        `initial_lookback=None` starts from the epoch: backfill, used only by offline replay.
        """
        cursor = self._cursor()
        if cursor is not None:
            since = cursor - self._overlap
        elif self._initial_lookback is None:
            since = EPOCH
        else:
            since = self._clock() - self._initial_lookback
        newest = cursor
        enqueued = 0
        for key in self._reader.poll(since):
            try:
                case = self._reader.get_case(key)
            except PermanentError:
                log.warning("skipping unreadable ticket %s", key, exc_info=True)
                continue
            revision = case_revision(case, bot_account_ids=self._bots)  # raw case, never redacted
            if self._queue.enqueue(case.source, case.key, revision):
                enqueued += 1
            if newest is None or case.updated > newest:
                newest = case.updated
        if newest is not None:
            newest = min(newest, self._clock())
            if cursor is None or newest > cursor:
                self._settings.set(
                    self._cursor_key, newest.astimezone(UTC).isoformat(), actor=ACTOR
                )
        return enqueued
