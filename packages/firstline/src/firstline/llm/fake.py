"""Deterministic scripted provider for tests, replay and evals."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import yaml
from pydantic import ValidationError

from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRequest,
    LLMResponse,
    LLMRetryable,
    Usage,
    schema_error_summary,
)

_ERRORS: dict[str, type[Exception]] = {
    "refusal": LLMRefusal,
    "retryable": LLMRetryable,
    "invalid": LLMOutputInvalid,
}


class FakeProvider:
    name = "fake"

    def __init__(self, script: dict[tuple[str, str], LLMResponse | Exception]) -> None:
        self._script = script
        self._raw_parsed: dict[tuple[str, str], dict[str, Any]] = {}

    @classmethod
    def from_yaml(cls, path: Path | str) -> FakeProvider:
        data: Any = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
        # A script is a list of calls, or a mapping with the calls under `llm` (the other
        # sections, such as `investigate`, belong to other fakes).
        entries: list[dict[str, Any]] = (
            cast(dict[str, Any], data).get("llm") or [] if isinstance(data, dict) else data
        )
        script: dict[tuple[str, str], LLMResponse | Exception] = {}
        raw: dict[tuple[str, str], dict[str, Any]] = {}
        for e in entries:
            key = (str(e["prompt"]), str(e["case"]))
            if "error" in e:
                if e["error"] not in _ERRORS:
                    raise ValueError(f"unknown error kind {e['error']!r} for {key}")
                script[key] = _ERRORS[e["error"]](f"scripted {e['error']} for {key}")
                continue
            r: dict[str, Any] = e["response"]
            u: dict[str, Any] = r.get("usage") or {}
            script[key] = LLMResponse(
                text=r.get("text", ""),
                parsed=None,
                usage=Usage(
                    int(u.get("input_tokens", 100)),
                    int(u.get("output_tokens", 50)),
                    int(u.get("cache_read_tokens", 0)),
                    int(u.get("cache_write_tokens", 0)),
                ),
                stop_reason=r.get("stop_reason", "end_turn"),
                model="",
            )
            if r.get("parsed") is not None:
                raw[key] = r["parsed"]
        out = cls(script)
        out._raw_parsed = raw
        return out

    def count_tokens(self, req: LLMRequest) -> int:
        return len(json.dumps(req.messages)) // 3 + len(req.system) // 3

    def complete(self, req: LLMRequest) -> LLMResponse:
        key = (req.prompt_tag.split("@", 1)[0], req.case_key)
        item = self._script[key]  # KeyError carries the key
        if isinstance(item, Exception):
            raise item
        parsed = item.parsed
        if req.output_schema is not None and parsed is None:
            # Like the real providers: validate the scripted parsed object, else the text.
            try:
                if key in self._raw_parsed:
                    parsed = req.output_schema.model_validate(self._raw_parsed[key])
                elif item.text:
                    parsed = req.output_schema.model_validate_json(item.text)
            except ValidationError as exc:
                raise LLMOutputInvalid(
                    f"output does not match schema: {schema_error_summary(exc)}",
                    usage=item.usage,
                ) from exc
        return LLMResponse(item.text, parsed, item.usage, item.stop_reason, item.model or req.model)
