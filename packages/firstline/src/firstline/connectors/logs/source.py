"""`NamedLogSource`: the `LogSource` the investigate lane calls, over configured backends."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from firstline.clock import utcnow
from firstline.config import (
    DatadogBackendConfig,
    ElasticBackendConfig,
    LogsConfig,
    LokiBackendConfig,
)
from firstline.connectors.logs.base import LogBackend, backend_errors
from firstline.connectors.logs.named import prepare
from firstline.connectors.logs.summary import build_summary
from firstline.ports.logs import LogQuery, LogQueryError, LogSummary

if TYPE_CHECKING:
    from firstline.safety.redact import Redactor


def build_backend(name: str, cfg: LogsConfig) -> LogBackend:
    """Construct the backend named `name`; backend modules are imported lazily."""
    backend_cfg = cfg.backends[name]
    if isinstance(backend_cfg, LokiBackendConfig):
        from firstline.connectors.logs.loki import LokiBackend

        return LokiBackend(backend_cfg, timeout=cfg.timeout_seconds)
    if isinstance(backend_cfg, DatadogBackendConfig):
        from firstline.connectors.logs.datadog import DatadogBackend

        return DatadogBackend(backend_cfg, timeout=cfg.timeout_seconds)
    assert isinstance(backend_cfg, ElasticBackendConfig)
    from firstline.connectors.logs.elastic import ElasticBackend

    groups = [tuple(q.indexes) for q in cfg.queries.values() if q.backend == name]
    return ElasticBackend(backend_cfg, index_groups=groups, timeout=cfg.timeout_seconds)


class NamedLogSource:
    def __init__(
        self,
        cfg: LogsConfig,
        *,
        backends: Mapping[str, LogBackend] | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._cfg = cfg
        self._clock = clock
        self._backends: dict[str, LogBackend] = dict(backends or {})

    def backend(self, name: str) -> LogBackend:
        backend = self._backends.get(name)
        if backend is None:
            backend = build_backend(name, self._cfg)
            self._backends[name] = backend
        return backend

    def summarize(self, query: LogQuery, *, redactor: Redactor | None = None) -> LogSummary:
        q = prepare(self._cfg, query, now=self._clock())
        if q.samples > 0 and redactor is None:
            raise LogQueryError(f"query {q.name!r}: samples are enabled but no redactor was given")
        # Building the backend resolves its secrets, so it runs inside the error mapping too.
        with backend_errors(self._cfg.backends[q.backend].type):
            backend = self.backend(q.backend)
            fetched = backend.fetch(q)
        return build_summary(
            q, fetched, source=backend.kind, max_kinds=self._cfg.max_kinds, redactor=redactor
        )
