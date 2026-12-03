"""Provider-neutral request/response types, the Provider protocol and gateway errors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ValidationError

Effort = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def __post_init__(self) -> None:
        if (
            min(
                self.input_tokens,
                self.output_tokens,
                self.cache_read_tokens,
                self.cache_write_tokens,
            )
            < 0
        ):
            raise ValueError("token counts must be >= 0")


@dataclass(frozen=True)
class ModelUsage:
    """What one model billed for a call (a call can run on several: a refusal fallback)."""

    model: str
    usage: Usage


@dataclass(frozen=True)
class LLMRequest:
    model: str
    system: str
    messages: list[dict[str, Any]]
    max_tokens: int
    effort: str
    prompt_tag: str
    prompt_sha: str
    case_key: str
    output_schema: type[BaseModel] | None = None

    def __post_init__(self) -> None:
        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be > 0")


@dataclass(frozen=True)
class LLMResponse:
    text: str
    parsed: BaseModel | None
    usage: Usage
    stop_reason: str
    model: str
    # The provider returned no usage: `usage` is zeros and the gateway settles at the estimate.
    usage_missing: bool = False


def schema_error_summary(exc: ValueError) -> str:
    """`loc:type` pairs for a schema failure, never the model's text.

    `str(ValidationError)` embeds `input_value=` (raw model output), so it must never be used
    in an error message that can reach the database or a log.
    """
    if not isinstance(exc, ValidationError):
        return type(exc).__name__
    pairs = [
        f"{'.'.join(str(p) for p in e['loc']) or '<root>'}:{e['type']}"
        for e in exc.errors(include_input=False, include_url=False, include_context=False)
    ]
    return "; ".join(pairs) or type(exc).__name__


class Provider(Protocol):
    name: str

    def complete(self, req: LLMRequest) -> LLMResponse: ...

    def count_tokens(self, req: LLMRequest) -> int: ...


class LLMRefusal(Exception):
    """The model refused to answer. `usage` is set when the provider reported the call's cost.

    `model_usage` splits that cost by the model that billed it (one entry per model, normally one;
    several when a refusal fallback ran), so the caller can price it; `usage` is their sum. It is
    empty when the provider does not report it (`complete`).
    """

    def __init__(
        self,
        message: str = "",
        *,
        usage: Usage | None = None,
        model_usage: tuple[ModelUsage, ...] = (),
    ) -> None:
        super().__init__(message)
        self.usage = usage
        self.model_usage = model_usage


class LLMRetryable(Exception):
    """Transient provider failure (rate limit, overload, timeout).

    `maybe_billed` is False when the failure provably happened before the provider accepted
    the request (a refused connection, a 429), so no cost can have been incurred.
    """

    def __init__(self, message: str = "", *, maybe_billed: bool = True) -> None:
        super().__init__(message)
        self.maybe_billed = maybe_billed


class LLMRejected(Exception):
    """The provider rejected the request itself (a 4xx that retrying cannot fix)."""

    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(message or f"provider rejected the request ({status})")
        self.status = status


class LLMOutputInvalid(Exception):
    """Output did not satisfy the requested schema. `usage` is set when the provider
    reported what the unusable call cost, so the gateway can settle it."""

    def __init__(self, message: str = "", *, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


class BudgetExceeded(Exception):
    def __init__(self, scope: Literal["run", "day", "month"], message: str = "") -> None:
        super().__init__(message or f"{scope} budget exceeded")
        self.scope = scope


class UnknownModelError(Exception):
    """No price for the model; fails closed."""
