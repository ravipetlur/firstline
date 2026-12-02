"""In-memory ticket source and notifier for tests and replay."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from firstline.actions.models import Note, SlackMessage
from firstline.case import Case, Comment
from firstline.connectors.base import NoteCapability, PermanentError

FAKE_BOT_ID = "firstline-bot"


class FakeTicketSource:
    def __init__(
        self,
        cases: list[Case],
        capability: NoteCapability = NoteCapability.JSM_INTERNAL,
        *,
        source: str = "fake",
    ) -> None:
        self.source = source
        self._cases: dict[str, Case] = {c.key: c.model_copy(deep=True) for c in cases}
        self._capability = capability
        self.posted: list[tuple[str, Note]] = []
        self.expected: dict[str, dict[str, str]] = {}
        self._seq = 0

    @classmethod
    def load_dir(cls, path: Path | str) -> FakeTicketSource:
        cases: list[Case] = []
        expected: dict[str, dict[str, str]] = {}
        for f in sorted(Path(path).glob("*.json")):
            raw: dict[str, Any] = json.loads(f.read_text(encoding="utf-8"))
            exp = raw.pop("expected", None)
            case = Case.model_validate(raw)
            cases.append(case)
            if exp is not None:
                expected[case.key] = {str(k): str(v) for k, v in exp.items()}
        src = cls(cases)
        src.expected = expected
        return src

    @classmethod
    def load_sources(cls, path: Path | str) -> dict[str, FakeTicketSource]:
        """Load a fixture dir that may mix sources: one fake per `source` value."""
        cases: dict[str, list[Case]] = {}
        expected: dict[str, dict[str, dict[str, str]]] = {}
        owner: dict[str, str] = {}
        for f in sorted(Path(path).glob("*.json")):
            raw: dict[str, Any] = json.loads(f.read_text(encoding="utf-8"))
            exp = raw.pop("expected", None)
            case = Case.model_validate(raw)
            if case.key in owner:
                raise ValueError(
                    f"ticket {case.key} appears in sources {owner[case.key]} and {case.source}"
                )
            owner[case.key] = case.source
            cases.setdefault(case.source, []).append(case)
            if exp is not None:
                expected.setdefault(case.source, {})[case.key] = {
                    str(k): str(v) for k, v in exp.items()
                }
        sources: dict[str, FakeTicketSource] = {}
        for name, group in cases.items():
            src = cls(group, source=name)
            src.expected = expected.get(name, {})
            sources[name] = src
        return sources

    def _get(self, key: str) -> Case:
        try:
            return self._cases[key]
        except KeyError:
            raise PermanentError(f"unknown ticket {key}") from None

    def poll(self, since: datetime) -> list[str]:
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone-aware")
        hits = [c for c in self._cases.values() if c.updated >= since]
        return [c.key for c in sorted(hits, key=lambda c: (c.updated, c.key))]

    def get_case(self, key: str) -> Case:
        return self._get(key).model_copy(deep=True)

    def edit(self, key: str, **changes: Any) -> None:
        """Test helper: mutate fields of a ticket and bump `updated`."""
        case = self._get(key)
        for name in changes:
            if name not in Case.model_fields:
                raise AttributeError(name)
        data = case.model_dump()
        data.update(changes)
        if "updated" not in changes:
            data["updated"] = case.updated + timedelta(seconds=1)
        self._cases[key] = Case.model_validate(data)

    def capability(self, key: str) -> NoteCapability:
        return self._capability

    def post_internal_note(self, key: str, note: Note) -> str:
        case = self._get(key)
        self._seq += 1
        comment_id = f"fake-note-{self._seq}"
        case.updated = case.updated + timedelta(seconds=1)
        case.comments.append(
            Comment(
                id=comment_id,
                author_id=FAKE_BOT_ID,
                body=note.to_plain(),
                created=case.updated,
                internal=True,
            )
        )
        self.posted.append((key, note))
        return comment_id

    def find_note_by_marker(self, key: str, marker: str) -> str | None:
        for c in self._get(key).comments:
            # Only internal comments or the bot's own: a customer must not be able to type
            # the marker into a public comment and suppress Firstline's real note.
            if not (c.internal or c.author_id in {FAKE_BOT_ID}):
                continue
            if marker in c.body.splitlines():
                return c.id
        return None


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, SlackMessage]] = []

    def post_message(self, channel: str, message: SlackMessage) -> str:
        self.sent.append((channel, message))
        return f"fake-msg-{len(self.sent)}"
