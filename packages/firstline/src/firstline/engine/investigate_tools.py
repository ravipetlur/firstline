"""The investigate stage's agent tools over the real ports.

`tools_factory` builds one `InvestigateTools` per run from what the app wires in: the pack's KB,
the similar-ticket index, the `CodeReader` (for `recent_changes`) and the `LogSource` with its
config (for `summarize_logs`). Only `firstline.ports` types are used here, never connectors.

Every failure is a `ToolError` whose message is fixed text or built from config values only:
the model's own arguments, backend error text and secrets are never echoed. The adapter shows
that message as an error result, redacted with the case's Redactor like every other result.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError

from firstline.case import Case
from firstline.clock import utcnow
from firstline.config import LogsConfig
from firstline.ports.agent import ToolError
from firstline.ports.code import (
    CodeReader,
    CodeReaderError,
    InvalidRequestError,
    PathNotAllowedError,
    PathNotFoundError,
    QueryTimeoutError,
    RepoInfo,
    RepoUnavailableError,
    UnknownRepoError,
)
from firstline.ports.logs import (
    ArgValue,
    LogQuery,
    LogQueryError,
    LogSource,
    LogSourceError,
    LogSummary,
)
from firstline.safety.redact import Redactor
from firstline.tools.kb import MarkdownKB
from firstline.tools.similar import SimilarIndex

__all__ = ["MAX_COMMITS", "InvestigateTools", "render_log_summary", "tools_factory"]

log = logging.getLogger(__name__)

MAX_COMMITS = 20
MAX_SINCE_DAYS = 365
LOGS_NOT_CONFIGURED = "log source not configured"
NO_REPOS = "no code repositories configured"
_INT = re.compile(r"-?\d{1,18}")
_TENANT_ARG = "tenant"
# One short message per code reader error. The reader's own messages are safe, but some name
# the model's repo or path, so the model gets these instead.
_CODE_ERRORS: tuple[tuple[type[CodeReaderError], str], ...] = (
    (PathNotAllowedError, "path not allowed"),
    (PathNotFoundError, "path not found"),
    (InvalidRequestError, "invalid request"),
    (QueryTimeoutError, "the code reader timed out"),
    (RepoUnavailableError, "repo not available (mirror not synced)"),
)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def _ts(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def render_log_summary(summary: LogSummary) -> str:
    """A `LogSummary` as compact text: window, total, bucket counts, top kinds, samples."""
    lines = [
        f"log query {summary.query} from {_ts(summary.start)} to {_ts(summary.end)}"
        f" (source {summary.source}, errors only: {'yes' if summary.errors_only else 'no'})",
        f"total: {summary.total} (truncated: {'yes' if summary.truncated else 'no'};"
        f" {summary.sampled} lines sampled for kinds)",
    ]
    if summary.buckets:
        counts = ", ".join(str(b.count) for b in summary.buckets)
        lines.append(
            f"counts per {summary.bucket_seconds}s from {_ts(summary.buckets[0].start)}: {counts}"
        )
    if summary.error_kinds:
        lines.append(f"top kinds ({len(summary.error_kinds)} of {summary.distinct_kinds}):")
        lines += [
            f"- {k.count}x {k.template} (first {_ts(k.first_seen)}, last {_ts(k.last_seen)})"
            for k in summary.error_kinds
        ]
    if summary.samples:
        lines.append("samples:")
        lines += [f"- {s}" for s in summary.samples]
    return "\n".join(lines)


class InvestigateTools:
    """`AgentTools` for one run. `case` is the redacted case; `redactor` is its Redactor."""

    def __init__(
        self,
        *,
        kb: MarkdownKB,
        index: SimilarIndex | None,
        case: Case,
        redactor: Redactor,
        code: CodeReader | None,
        logs: LogSource | None,
        logs_cfg: LogsConfig | None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._kb = kb
        self._index = index
        self._case = case
        self._redactor = redactor
        self._code = code
        self._logs = logs
        self._logs_cfg = logs_cfg
        self._clock = clock

    # -- logs --------------------------------------------------------------------------

    def summarize_logs(self, query_name: str, args: dict[str, str], window_hours: int) -> str:
        source, cfg = self._logs, self._logs_cfg
        if source is None or cfg is None:
            raise ToolError(LOGS_NOT_CONFIGURED)
        query_cfg = cfg.queries.get(query_name)
        if query_cfg is None:  # nothing is sent for a name the operator did not define
            raise ToolError(f"unknown log query; configured: {', '.join(cfg.queries) or 'none'}")
        if _TENANT_ARG in args:
            raise ToolError("the tenant comes from the ticket, not from args")
        coerced: dict[str, ArgValue] = {}
        for key, value in args.items():
            param = query_cfg.params.get(key)
            # Only the declared type is applied; anything else is left for the source to refuse.
            if param is not None and param.type == "int" and _INT.fullmatch(value):
                coerced[key] = int(value)
            else:
                coerced[key] = value
        hours = _clamp(window_hours, 1, cfg.max_window_hours)
        end = self._clock()
        try:
            query = LogQuery(
                name=query_name,
                args=coerced,
                start=end - timedelta(hours=hours),
                end=end,
                tenant=cfg.tenant_for(self._case.reporter_org),
            )
        except ValidationError:  # its text embeds the input
            raise ToolError("log query rejected: invalid args") from None
        try:
            summary = source.summarize(query, redactor=self._redactor)
        except LogQueryError as exc:  # names the query and arg, never a value
            raise ToolError(f"log query rejected: {exc}") from None
        except LogSourceError as exc:
            retryable = bool(exc.retryable)
            log.warning("investigate: log query %s failed (%s)", query_name, type(exc).__name__)
            message = "logs unavailable (temporary)" if retryable else "logs unavailable"
            raise ToolError(message, retryable=retryable) from None
        except ValidationError:  # a malformed backend response
            log.warning("investigate: log query %s returned a malformed summary", query_name)
            raise ToolError("logs unavailable") from None
        return render_log_summary(summary)

    # -- code --------------------------------------------------------------------------

    def recent_changes(
        self, repo: str, path: str | None, since_days: int
    ) -> list[tuple[str, str, str]]:
        """(sha, ISO date in UTC, subject) for up to MAX_COMMITS commits, newest first."""
        if self._code is None:
            raise ToolError(NO_REPOS)
        since = self._clock() - timedelta(days=_clamp(since_days, 1, MAX_SINCE_DAYS))
        try:
            commits = self._code.recent_changes(repo, path, since=since, max_commits=MAX_COMMITS)
        except UnknownRepoError:
            known = ", ".join(r.name for r in self._safe_repos()) or "none"
            raise ToolError(f"unknown repo; known: {known}") from None
        except CodeReaderError as exc:
            if isinstance(exc, RepoUnavailableError | QueryTimeoutError):
                log.warning("investigate: recent_changes failed (%s)", type(exc).__name__)
            raise ToolError(_code_message(exc)) from None
        return [
            (c.sha, c.date.astimezone(UTC).isoformat(timespec="seconds"), c.subject)
            for c in commits
        ]

    def _safe_repos(self) -> list[RepoInfo]:
        try:
            return list(self._code.repos()) if self._code is not None else []
        except CodeReaderError:
            return []

    # -- pack --------------------------------------------------------------------------

    def kb_search(self, query: str) -> str:
        hits = self._kb.search(query)
        if not hits:
            return "No matching articles."
        return "\n".join(f"{h.path}: {h.title} - {h.snippet}" for h in hits)

    def similar_tickets(self) -> str:
        hits = self._index.query(self._case) if self._index is not None else []
        if not hits:
            return "no similar tickets"
        return "\n".join(f"{h.key}: {h.title}" for h in hits)


def _code_message(exc: CodeReaderError) -> str:
    for kind, message in _CODE_ERRORS:
        if isinstance(exc, kind):
            return message
    return "code reader error"


def tools_factory(
    *,
    kb: MarkdownKB,
    index: SimilarIndex | None,
    code: CodeReader | None,
    logs: LogSource | None,
    logs_cfg: LogsConfig | None,
    clock: Callable[[], datetime] = utcnow,
) -> Callable[[Case, Redactor], InvestigateTools]:
    """The `tools_factory` InvestigateJob calls with the redacted case and its Redactor.

    The log tenant comes from `logs_cfg.tenant_for(case.reporter_org)`; `reporter_org` is
    never redacted, and the model cannot pass a tenant.
    """

    def build(case: Case, redactor: Redactor) -> InvestigateTools:
        return InvestigateTools(
            kb=kb,
            index=index,
            case=case,
            redactor=redactor,
            code=code,
            logs=logs,
            logs_cfg=logs_cfg,
            clock=clock,
        )

    return build
