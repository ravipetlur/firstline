"""Nothing unredacted reaches the model: a planted secret and the ticket's email, returned by
each kind of investigate tool, reach the provider only as their placeholders."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from firstline.agents.local import LocalAgent
from firstline.agents.local.loop import ANSWER_TOOL
from firstline.config import ModelPrice
from firstline.llm.converse import ToolResultsTurn
from firstline.llm.fake import FakeCall, FakeProvider, FakeTurn
from firstline.llm.pricing import Pricing
from firstline.ports.agent import AgentLimits, InvestigationRequest, ToolError
from firstline.safety.redact import Redactor

MODEL = "test-model"
CASE = "case-1"
KEY = b"test-secret"
SECRET = "AKIAABCDEFGHIJKLMNOP"
EMAIL = "jane.doe@acme.example"
ANSWER: dict[str, object] = {
    "summary": "A key is checked in.",
    "likely_cause": "Configuration.",
    "confidence": "low",
    "evidence": [{"kind": "code", "ref": "acme-api:config/settings.py:L1", "detail": "Key."}],
    "what_to_check": ["Rotate the key."],
    "needs_engineering": True,
}


class LeakyTools:
    def summarize_logs(self, query_name: str, args: dict[str, str], window_hours: int) -> str:
        return "no logs"

    def recent_changes(
        self, repo: str, path: str | None, since_days: int
    ) -> list[tuple[str, str, str]]:
        return []

    def kb_search(self, query: str) -> str:
        return f"Rotate key {SECRET}; the owner is {EMAIL}.\n"

    def similar_tickets(self) -> str:
        # Against the ToolError contract: the guard still redacts what the model sees.
        raise ToolError(f"lookup failed for {EMAIL} ({SECRET})")


def test_planted_secret_never_reaches_provider(tmp_path: Path) -> None:
    root = tmp_path / "snap"
    (root / "acme-api" / "config").mkdir(parents=True)
    (root / "acme-api" / "notes").mkdir()
    (root / "acme-api" / "config" / "settings.py").write_text(
        f"AWS_KEY = '{SECRET}'\nOWNER = '{EMAIL}'\n"
    )
    (root / "acme-api" / "notes" / f"{SECRET}.txt").write_text("x\n")
    (root / "acme-api" / "notes" / f"{EMAIL}.txt").write_text("x\n")
    provider = FakeProvider(
        {},
        turns={
            ("investigate", CASE): [
                FakeTurn(
                    calls=(
                        FakeCall("Read", {"file_path": "acme-api/config/settings.py"}),
                        FakeCall("Grep", {"pattern": "AWS_KEY|OWNER", "output_mode": "content"}),
                        FakeCall("Glob", {"pattern": "*.txt"}),
                        FakeCall("kb_search", {"query": "key rotation"}),
                        FakeCall("similar_tickets", {}),
                    )
                ),
                FakeTurn(calls=(FakeCall(ANSWER_TOOL, ANSWER),)),
            ]
        },
    )
    pricing = Pricing({MODEL: ModelPrice(input=Decimal(1), output=Decimal(10))})
    req = InvestigationRequest(
        run_id="run-1",
        case_key=CASE,
        # As the ticket arrived: the loop redacts the first message once more.
        case_text=f"{EMAIL} writes: our key {SECRET} stopped working.",
        triage_summary="route=bug",
        snapshot_root=root,
        repos=["acme-api"],
        log_queries=[],
        redactor=Redactor(CASE, KEY),
        tools=LeakyTools(),
        limits=AgentLimits(
            model=MODEL,
            effort="low",
            max_turns=5,
            max_tool_calls=10,
            max_budget_usd=Decimal(1),
            max_spend_usd=Decimal(2),
        ),
        checkpoint=lambda: True,
    )
    result = LocalAgent(
        provider, pricing, system_prompts={"investigate": "Test prompt."}
    ).investigate(req)
    assert result.terminal == "completed"

    requests = provider.converse_requests
    assert len(requests) == 2
    for sent in requests:
        assert SECRET not in repr(sent) and EMAIL not in repr(sent)
    reference = Redactor(CASE, KEY)
    secret_placeholder = reference.redact(SECRET)
    email_placeholder = reference.redact(EMAIL)
    assert secret_placeholder != SECRET and email_placeholder != EMAIL
    first = repr(requests[0].turns[0])
    assert secret_placeholder in first and email_placeholder in first

    turn = requests[1].turns[-1]
    assert isinstance(turn, ToolResultsTurn)
    read, grep, glob, kb, failed = turn.results
    for res in (read, grep, kb, failed):
        assert secret_placeholder in res.content and email_placeholder in res.content, res.name
    assert failed.is_error
    # File names are redacted whole (the email's span takes in the file extension).
    assert "<SECRET_" in glob.content and "<EMAIL_" in glob.content
    assert SECRET not in result.model_dump_json() and EMAIL not in result.model_dump_json()
