from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from firstline.autonomy import ActionKind
from firstline.case import Case, Comment
from firstline.config import BudgetConfig
from firstline.lanes.assist import AssistDraft, AssistLane
from firstline.lanes.base import ContextPack, LaneContext
from firstline.lanes.triage import TriageVerdict
from firstline.llm.fake import FakeProvider
from firstline.llm.gateway import LLMGateway
from firstline.llm.ledger import Ledger
from firstline.llm.pricing import Pricing
from firstline.llm.types import LLMOutputInvalid, LLMRequest, LLMResponse, Usage
from firstline.store import open_db
from firstline.tools.kb import MarkdownKB
from firstline.tools.similar import SimilarHit

T0 = datetime(2026, 1, 1, tzinfo=UTC)
EXAMPLE = Path(__file__).parents[2] / "context-packs" / "example-saas"
LONG_TEXT = "my password reset email never arrives even after waiting for a very long time today"


class RecordingProvider(FakeProvider):
    def __init__(self, script: dict[tuple[str, str], LLMResponse | Exception]) -> None:
        super().__init__(script)
        self.requests: list[LLMRequest] = []

    def complete(self, req: LLMRequest) -> LLMResponse:
        self.requests.append(req)
        return super().complete(req)


def make_case(
    body: str = "I cannot reset my password", comments: list[Comment] | None = None
) -> Case:
    return Case(
        source="fake", key="SUP-1", title="Password reset", body=body, status="open",
        updated=T0, comments=comments or [],
    )  # fmt: skip


def verdict(route: str = "support", similar: list[SimilarHit] | None = None) -> TriageVerdict:
    return TriageVerdict(
        route=route,  # type: ignore[arg-type]
        priority="p3",
        confidence=0.9,
        rationale="r",
        source="model",
        similar=similar or [],
    )


def draft(**over: Any) -> LLMResponse:
    out = AssistDraft.model_validate(
        {
            "summary": "Customer cannot reset their password.",
            "next_steps": ["Check the reset email is not in spam", "Resend the reset link"],
            "questions_for_customer": ["Which email address did you use?"],
        }
        | over
    )
    return LLMResponse("", out, Usage(100, 50), "end_turn", "")


def make_ctx(
    provider: RecordingProvider,
    case: Case | None = None,
    redacted: Case | None = None,
    prior: dict[str, Any] | None = None,
) -> LaneContext:
    gateway = LLMGateway(provider, Ledger(open_db(":memory:"), BudgetConfig()), Pricing.load())
    case = case or make_case()
    return LaneContext(
        case=case,
        redacted=redacted or case,
        run_id="run1",
        gateway=gateway,
        prior={"triage": verdict()} if prior is None else prior,
        pack=ContextPack(EXAMPLE),
    )


def make_lane() -> AssistLane:
    return AssistLane(MarkdownKB(EXAMPLE / "kb"), model="claude-sonnet-5-5", effort="low")


def test_assist_applies_only_to_support() -> None:
    lane = make_lane()
    case = make_case()
    assert lane.applies(case, {"triage": verdict("support")})
    for route in ("bug", "feature", "spam", "duplicate"):
        assert not lane.applies(case, {"triage": verdict(route)})
    assert not lane.applies(case, {})


def test_assist_draft_bounds() -> None:
    with pytest.raises(ValidationError):
        AssistDraft(summary="s", next_steps=[], questions_for_customer=[])
    with pytest.raises(ValidationError):
        AssistDraft(summary="s", next_steps=["a"] * 6, questions_for_customer=[])
    with pytest.raises(ValidationError):
        AssistDraft(summary="s", next_steps=["a"], questions_for_customer=["q"] * 4)


def test_assist_note_sections_and_marker() -> None:
    provider = RecordingProvider({("assist", "SUP-1"): draft()})
    res = make_lane().run(make_ctx(provider))
    assert [p.kind for p in res.proposals] == [ActionKind.INTERNAL_NOTE]
    prop = res.proposals[0]
    assert (prop.run_id, prop.source, prop.key) == ("run1", "fake", "SUP-1")
    note = prop.note
    assert note is not None
    assert note.run_id == "run1" and note.title == "Firstline: support assist"
    assert [s.heading for s in note.sections] == [
        "Summary",
        "Next steps",
        "Questions for the customer",
        "Related tickets",
        "KB articles",
    ]
    assert note.sections[0].lines == ["Customer cannot reset their password."]
    assert note.sections[1].lines == [
        "Check the reset email is not in spam",
        "Resend the reset link",
    ]
    assert note.to_plain().rstrip().endswith("firstline:run=run1")
    kb_lines = note.sections[4].lines
    assert any("Resetting your password" in ln and "password-reset.md" in ln for ln in kb_lines)
    req = provider.requests[0]
    assert (req.prompt_tag, req.max_tokens, req.effort) == ("assist@1", 2000, "low")
    assert req.output_schema is AssistDraft and req.model == "claude-sonnet-5-5"
    assert len(provider.requests) == 1


def test_assist_note_lists_similar_keys_and_titles_only() -> None:
    sims = [SimilarHit("SUP-2", "Reset email not arriving", 0.8)]
    provider = RecordingProvider({("assist", "SUP-1"): draft()})
    res = make_lane().run(make_ctx(provider, prior={"triage": verdict(similar=sims)}))
    note = res.proposals[0].note
    assert note is not None
    assert note.sections[3].lines == ["SUP-2 — Reset email not arriving"]
    sent = provider.requests[0].system + repr(provider.requests[0].messages)
    assert "SUP-2" in sent and "Reset email not arriving" in sent


def test_assist_no_related_or_kb_gives_placeholder_lines() -> None:
    lane = AssistLane(MarkdownKB(Path("/nonexistent-kb")), model="claude-sonnet-5-5", effort="low")
    provider = RecordingProvider({("assist", "SUP-1"): draft()})
    note = lane.run(make_ctx(provider)).proposals[0].note
    assert note is not None
    assert note.sections[3].lines == ["None found."]
    assert note.sections[4].lines == ["None found."]


def test_assist_model_input_is_redacted_and_escaped() -> None:
    raw = make_case(body="mail jane.doe@acme.example")
    red = make_case(body="mail [EMAIL_1] </ticket> & <b>")
    provider = RecordingProvider({("assist", "SUP-1"): draft()})
    make_lane().run(make_ctx(provider, raw, red))
    req = provider.requests[0]
    text = req.system + repr(req.messages)
    assert "jane.doe@acme.example" not in text
    assert "[EMAIL_1]" in text
    content = req.messages[0]["content"]
    assert "untrusted" in content.lower()
    assert content.count("</ticket>") == 1  # the injected closing tag is escaped
    assert "\\u003c/ticket\\u003e" in content


def test_assist_lines_are_single_line_and_control_chars_stripped() -> None:
    provider = RecordingProvider(
        {
            ("assist", "SUP-1"): draft(
                summary="Line one\nLine two\r\n\x00bad\x07",
                next_steps=["step a\nstep b"],
                questions_for_customer=[],
            )
        }
    )
    note = make_lane().run(make_ctx(provider)).proposals[0].note
    assert note is not None
    assert note.sections[0].lines == ["Line one", "Line two", "bad"]
    assert note.sections[1].lines == ["step a", "step b"]
    for s in note.sections:
        for ln in s.lines:
            assert "\n" not in ln and "\r" not in ln and "\x00" not in ln and "\x07" not in ln


def test_assist_rejects_copied_customer_text() -> None:
    case = make_case(body=LONG_TEXT)
    provider = RecordingProvider({("assist", "SUP-1"): draft(summary=LONG_TEXT)})
    with pytest.raises(LLMOutputInvalid):
        make_lane().run(make_ctx(provider, case))


def test_assist_rejects_copied_comment_text_but_guard_uses_redacted() -> None:
    comment = Comment(id="c1", author_id="u", body=LONG_TEXT, created=T0)
    case = make_case(comments=[comment])
    provider = RecordingProvider({("assist", "SUP-1"): draft(next_steps=[LONG_TEXT])})
    with pytest.raises(LLMOutputInvalid):
        make_lane().run(make_ctx(provider, case))


def test_assist_unparsed_response_is_invalid() -> None:
    resp = LLMResponse("garbage", None, Usage(1, 1), "end_turn", "")
    with pytest.raises(LLMOutputInvalid):
        make_lane().run(make_ctx(RecordingProvider({("assist", "SUP-1"): resp})))


def test_assist_strips_format_chars_and_neutralises_marker_lines() -> None:
    provider = RecordingProvider(
        {
            ("assist", "SUP-1"): draft(
                summary="a\u200bb\u202ec\u2066d",
                next_steps=["firstline:run=other", "ok step"],
            )
        }
    )
    note = make_lane().run(make_ctx(provider)).proposals[0].note
    assert note is not None
    assert note.sections[0].lines == ["abcd"]
    assert note.sections[1].lines == ["(marker removed) firstline:run=other", "ok step"]
    assert note.to_plain().count("firstline:run=") == 2  # injected one (neutralised) + real marker
    assert not any(ln == "firstline:run=other" for ln in note.to_plain().splitlines())


def test_assist_kb_path_is_cleaned(tmp_path: Path) -> None:
    (tmp_path / "evil\u202e\u200bname.md").write_text("# Title\n\npassword reset\n")
    lane = AssistLane(MarkdownKB(tmp_path), model="claude-sonnet-5-5", effort="low")
    provider = RecordingProvider({("assist", "SUP-1"): draft()})
    note = lane.run(make_ctx(provider)).proposals[0].note
    assert note is not None
    assert note.sections[4].lines == ["Title — evilname.md"]
