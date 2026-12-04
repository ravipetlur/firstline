"""Deterministic scripted provider for tests, replay and evals."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast, get_args

import yaml
from pydantic import ValidationError

from firstline.llm.converse import (
    AssistantTurn,
    ConverseRequest,
    ConverseResponse,
    ModelUsage,
    ToolCall,
)
from firstline.llm.types import (
    LLMOutputInvalid,
    LLMRefusal,
    LLMRejected,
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


StopKind = Literal["tool_use", "end_turn", "max_tokens", "other"]
TurnError = Literal["retryable", "retryable_unbilled", "rejected", "refusal"]


@dataclass(frozen=True)
class FakeCall:
    name: str
    arguments: Mapping[str, object] | None = None
    invalid_json: bool = False
    id: str | None = None


@dataclass(frozen=True)
class FakeTurn:
    calls: tuple[FakeCall, ...] = ()
    text: str = ""
    stop: StopKind | None = None
    usage: tuple[ModelUsage, ...] | None = None
    error: TurnError | None = None
    block: threading.Event | None = None


def _fake_turn_from_yaml(t: dict[str, Any], key: tuple[str, str]) -> FakeTurn:
    error = t.get("error")
    if error is not None and error not in get_args(TurnError):
        raise ValueError(f"unknown error kind {error!r} for {key}")
    stop = t.get("stop")
    if stop is not None and stop not in get_args(StopKind):
        raise ValueError(f"unknown stop {stop!r} for {key}")
    usage: tuple[ModelUsage, ...] | None = None
    if t.get("usage") is not None:
        u: dict[str, Any] = t["usage"]
        usage = (
            ModelUsage(
                "",
                Usage(
                    int(u.get("input_tokens", 100)),
                    int(u.get("output_tokens", 50)),
                    int(u.get("cache_read_tokens", 0)),
                    int(u.get("cache_write_tokens", 0)),
                ),
            ),
        )
    raw_calls: list[dict[str, Any]] = t.get("calls") or []
    calls = tuple(
        FakeCall(
            name=str(c["name"]),
            arguments=c.get("arguments"),
            invalid_json=bool(c.get("invalid_json", False)),
        )
        for c in raw_calls
    )
    return FakeTurn(
        calls=calls,
        text=str(t.get("text", "")),
        stop=stop,
        usage=usage,
        error=error,
    )


class FakeProvider:
    name = "fake"

    def __init__(
        self,
        script: dict[tuple[str, str], LLMResponse | Exception],
        *,
        turns: Mapping[tuple[str, str], Sequence[FakeTurn]] | None = None,
    ) -> None:
        self._script = script
        self._turns: dict[tuple[str, str], Sequence[FakeTurn]] = dict(turns or {})
        self._cursors: dict[tuple[str, str], int] = {}
        # A call abandoned by the loop can still be running on its own thread when the next
        # one starts: the cursor and the request log change under this lock.
        self._lock = threading.Lock()
        self.converse_requests: list[ConverseRequest] = []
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
        agent_turns: dict[tuple[str, str], Sequence[FakeTurn]] = {}
        if isinstance(data, dict):
            raw_entries: list[dict[str, Any]] = cast(dict[str, Any], data).get("agent_turns") or []
            for e in raw_entries:
                key = (str(e["prompt"]), str(e["case"]))
                raw_turns: list[dict[str, Any]] = e.get("turns") or []
                agent_turns[key] = [_fake_turn_from_yaml(t, key) for t in raw_turns]
        out = cls(script, turns=agent_turns)
        out._raw_parsed = raw
        return out

    def model_available(self, model: str) -> bool | None:
        return True

    def converse(self, req: ConverseRequest) -> ConverseResponse:
        key = (req.prompt_tag.split("@", 1)[0], req.case_key)
        with self._lock:
            self.converse_requests.append(req)
            cursor = self._cursors.get(key, 0)
            self._cursors[key] = cursor + 1
        scripted = self._turns.get(key, ())
        turn = scripted[cursor] if cursor < len(scripted) else FakeTurn()
        if turn.block is not None:
            turn.block.wait()
        # Usage scripted without a model (YAML) is stamped with the request's model.
        usage = tuple(
            ModelUsage(m.model or req.model, m.usage)
            for m in (turn.usage or (ModelUsage(req.model, Usage(100, 50)),))
        )
        if turn.error is not None:
            msg = f"scripted {turn.error} for {key}"
            if turn.error == "retryable":
                raise LLMRetryable(msg)
            if turn.error == "retryable_unbilled":
                raise LLMRetryable(msg, maybe_billed=False)
            if turn.error == "rejected":
                raise LLMRejected(400, msg)
            total = Usage(
                sum(m.usage.input_tokens for m in usage),
                sum(m.usage.output_tokens for m in usage),
                sum(m.usage.cache_read_tokens for m in usage),
                sum(m.usage.cache_write_tokens for m in usage),
            )
            raise LLMRefusal(msg, usage=total, model_usage=usage)
        calls = tuple(
            ToolCall(
                id=c.id if c.id is not None else f"fake-{cursor}-{n}",
                name=c.name,
                arguments=None if c.invalid_json else (c.arguments or {}),
                error="arguments are not valid JSON" if c.invalid_json else None,
            )
            for n, c in enumerate(turn.calls)
        )
        stop: StopKind = turn.stop or ("tool_use" if calls else "end_turn")
        return ConverseResponse(
            turn=AssistantTurn(turn.text, calls, state=("fake", cursor)),
            usage=usage,
            stop=stop,
        )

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
