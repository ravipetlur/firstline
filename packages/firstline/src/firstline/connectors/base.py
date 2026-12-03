"""Connector protocols. Readers are read-only; writers and notifiers are used by Writeback only."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Protocol

from firstline.actions.models import Note, SlackMessage
from firstline.case import Case

# GitHub comments are public: these sources have no internal-note path at all.
SOURCES_WITHOUT_INTERNAL_NOTES: frozenset[str] = frozenset({"github"})


class RetryableError(Exception):
    """Transient failure; the caller may retry.

    `retry_at` (timezone-aware), when set, is the earliest time a retry can succeed (a kill
    switch, a daily cap): the worker defers the job until then without using an attempt.
    """

    def __init__(self, *args: object, retry_at: datetime | None = None) -> None:
        super().__init__(*args)
        self.retry_at = retry_at


class PermanentError(Exception):
    """Failure that retrying will not fix."""


class VisibilityNotConfirmedError(PermanentError):
    """The server accepted a note but did not confirm it is internal (it may be public).

    Writeback records the write as uncertain and trips the kill switch.
    """


class NoteCapability(StrEnum):
    JSM_INTERNAL = "jsm_internal"
    RESTRICTED_VISIBILITY = "restricted_visibility"
    UNSUPPORTED = "unsupported"


class TicketReader(Protocol):
    source: str

    def poll(self, since: datetime) -> list[str]: ...

    def get_case(self, key: str) -> Case: ...


class NoteWriter(Protocol):
    def capability(self, key: str) -> NoteCapability: ...

    def post_internal_note(self, key: str, note: Note) -> str: ...

    def find_note_by_marker(self, key: str, marker: str) -> str | None: ...


class Notifier(Protocol):
    def post_message(self, channel: str, message: SlackMessage) -> str: ...
