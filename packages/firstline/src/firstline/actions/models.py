"""Proposal and note models passed from lanes to Writeback."""

from __future__ import annotations

from pydantic import BaseModel, Field

from firstline.autonomy import ActionKind
from firstline.case import RUN_MARKER_PREFIX
from firstline.ports.codehost import PullRequestDraft


class NoteSection(BaseModel):
    heading: str
    lines: list[str] = Field(default_factory=lambda: list[str]())


class Note(BaseModel):
    run_id: str
    title: str
    sections: list[NoteSection] = Field(default_factory=lambda: list[NoteSection]())

    @property
    def marker(self) -> str:
        return f"{RUN_MARKER_PREFIX}{self.run_id}"

    def to_plain(self) -> str:
        out: list[str] = [self.title]
        for section in self.sections:
            out.append("")
            out.append(section.heading)
            out.extend(section.lines)
        out.append("")
        out.append(self.marker)
        return "\n".join(out)


class SlackMessage(BaseModel):
    text: str
    link: str | None = None


class ActionProposal(BaseModel):
    kind: ActionKind
    run_id: str
    source: str
    key: str
    revision: str
    stage: str = "triage"
    note: Note | None = None
    slack: SlackMessage | None = None
    pr: PullRequestDraft | None = None
    payload: dict[str, str] = Field(default_factory=dict)
