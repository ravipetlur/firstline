"""FakeProvider error messages never carry model output."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel

from firstline.llm.fake import FakeProvider
from firstline.llm.types import LLMOutputInvalid, LLMRequest

LEAK = "jane.doe@acme.example"


class Draft(BaseModel):
    summary: str


def _req() -> LLMRequest:
    return LLMRequest(
        model="m",
        system="s",
        messages=[{"role": "user", "content": "x"}],
        max_tokens=10,
        effort="low",
        prompt_tag="assist@1",
        prompt_sha="0",
        case_key="SUP-1",
        output_schema=Draft,
    )


@pytest.mark.parametrize(
    "response",
    [
        f"parsed: {{summary: ['{LEAK}', '{LEAK}']}}",  # wrong type, parsed path
        f'text: "Sure, mail {LEAK} or {LEAK}"',  # not JSON, text path
    ],
)
def test_invalid_output_message_carries_no_model_text(tmp_path: Path, response: str) -> None:
    script = tmp_path / "s.yaml"
    script.write_text(f"- prompt: assist\n  case: SUP-1\n  response:\n    {response}\n")
    with pytest.raises(LLMOutputInvalid) as info:
        FakeProvider.from_yaml(script).complete(_req())
    assert LEAK not in str(info.value)
