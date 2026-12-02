"""`firstline doctor` logs check: configuration summary, secrets and one cheap read per backend."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from firstline.config import (
    ConfigError,
    DatadogBackendConfig,
    ElasticBackendConfig,
    LogsConfig,
    LokiBackendConfig,
    SecretRef,
)
from firstline.connectors.logs.base import LogBackend, backend_errors
from firstline.connectors.logs.source import build_backend


def _secrets(
    backend: LokiBackendConfig | DatadogBackendConfig | ElasticBackendConfig,
) -> list[tuple[str, SecretRef]]:
    pairs: list[tuple[str, SecretRef | None]]
    if isinstance(backend, LokiBackendConfig):
        pairs = [("token", backend.token)]
    elif isinstance(backend, DatadogBackendConfig):
        pairs = [("api_key", backend.api_key), ("app_key", backend.app_key)]
    else:
        pairs = [("api_key", backend.api_key), ("password", backend.password)]
    return [(field, ref) for field, ref in pairs if ref is not None]


def check_logs(
    cfg: LogsConfig | None,
    *,
    offline: bool,
    now: datetime,
    backends: Mapping[str, LogBackend] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Return `(lines, warnings, errors)`; offline makes no network call."""
    if cfg is None:
        return ["logs: not configured"], [], []
    lines: list[str] = []
    warnings: list[str] = []
    errors: list[str] = []
    q = len(cfg.queries)
    lines.append(
        f"logs: {len(cfg.backends)} backend(s), {q} named quer{'y' if q == 1 else 'ies'},"
        f" max window {cfg.max_window_hours}h, {len(cfg.tenants)} tenant mapping(s)"
    )
    for name, query in cfg.queries.items():
        scoped = ", tenant-scoped" if cfg.is_tenant_scoped(name) else ""
        lines.append(
            f"logs query {name}: backend {query.backend} ({cfg.backends[query.backend].type}),"
            f" params [{', '.join(query.params)}]{scoped}"
        )
    for name, backend_cfg in cfg.backends.items():
        kind = backend_cfg.type
        secrets_ok = True
        for field, ref in _secrets(backend_cfg):
            try:
                ref.resolve(f"logs.backends.{name}.{field}")
                lines.append(f"secret logs.backends.{name}.{field}: {ref.env_name} set")
            except ConfigError as exc:
                secrets_ok = False
                (warnings if offline else errors).append(str(exc))
        if offline:
            lines.append(f"logs backend {name} ({kind}): check skipped (--offline)")
            continue
        if not secrets_ok:
            continue
        try:
            with backend_errors(kind):
                backend = (backends or {}).get(name) or build_backend(name, cfg)
                lines.append(f"logs backend {name} ({kind}): {backend.check(now)}")
        except Exception as exc:
            errors.append(f"logs backend {name}: {type(exc).__name__}: {str(exc)[:200]}")
    return lines, warnings, errors
