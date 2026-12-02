"""Deterministic routing rules loaded from a context pack's routing.yaml."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

import regex
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from firstline.case import Case
from firstline.config import ConfigError

Route = Literal["support", "bug", "feature", "spam", "duplicate"]
Priority = Literal["p1", "p2", "p3", "p4"]


MAX_MATCH_CHARS = 10_000  # text beyond this is never shown to a rule regex
MATCH_TIMEOUT_S = 0.05  # per search; a timeout counts as "no match" for that rule

log = logging.getLogger(__name__)


class RuleWhen(BaseModel):
    """All given conditions must hold. Regexes are case-insensitive searches."""

    model_config = ConfigDict(extra="forbid")

    title_regex: str | None = None
    body_regex: str | None = None
    reporter_org: str | None = None

    @field_validator("title_regex", "body_regex")
    @classmethod
    def _compiles(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                regex.compile(value)
            except regex.error as exc:
                raise ValueError(f"invalid regex {value!r}: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _has_condition(self) -> Self:
        if self.title_regex is None and self.body_regex is None and self.reporter_org is None:
            raise ValueError("`when` needs at least one condition")
        return self

    def matches(self, case: Case, *, timeout_s: float | None = None) -> bool:
        """Raises TimeoutError if a regex exceeds `timeout_s` (default MATCH_TIMEOUT_S)."""
        timeout = MATCH_TIMEOUT_S if timeout_s is None else timeout_s
        title, body = case.title[:MAX_MATCH_CHARS], case.body[:MAX_MATCH_CHARS]
        flags = regex.IGNORECASE
        if self.title_regex is not None and not regex.search(
            self.title_regex, title, flags, timeout=timeout
        ):
            return False
        if self.body_regex is not None and not regex.search(
            self.body_regex, body, flags, timeout=timeout
        ):
            return False
        if self.reporter_org is not None:
            org = case.reporter_org
            if org is None or org.casefold() != self.reporter_org.casefold():
                return False
        return True


class RuleThen(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: Route | None = None
    priority: Priority | None = None
    labels: list[str] = Field(default_factory=lambda: list[str]())


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    when: RuleWhen
    then: RuleThen
    final: bool = False


@dataclass(frozen=True)
class RuleMatch:
    rules: list[Rule]
    timeouts: list[str]  # names of rules whose regex timed out (treated as no match)


class RuleSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: list[Rule] = Field(default_factory=lambda: list[Rule]())

    @classmethod
    def from_yaml(cls, path: Path | str) -> RuleSet:
        p = Path(path)
        try:
            raw: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ConfigError(f"cannot read routing rules {p}: {exc}") from exc
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConfigError(f"routing rules {p} must be a mapping with a `rules` list")
        try:
            return cls.model_validate(raw)
        except ValidationError as exc:
            raise ConfigError(f"invalid routing rules {p}: {exc}") from exc

    def evaluate(self, case: Case, *, timeout_s: float | None = None) -> RuleMatch:
        """Matching rules in order, stopping after the first `final` one.

        `timeout_s` bounds each regex search (default MATCH_TIMEOUT_S); offline replay passes
        a looser one so a busy machine cannot change its verdicts."""
        out: list[Rule] = []
        timeouts: list[str] = []
        for rule in self.rules:
            try:
                hit = rule.when.matches(case, timeout_s=timeout_s)
            except TimeoutError:
                log.warning("routing rule %s timed out; treated as no match", rule.name)
                timeouts.append(rule.name)
                continue
            if hit:
                out.append(rule)
                if rule.final:
                    break
        return RuleMatch(out, timeouts)

    def match(self, case: Case) -> list[Rule]:
        return self.evaluate(case).rules
