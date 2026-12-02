"""Operator-facing code reader helpers: open the reader, sync mirrors, doctor checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from firstline.config import ConfigError, FirstlineConfig
from firstline.connectors.code.catalog import REPOS_FILE, RepoCatalog, RepoSpec
from firstline.connectors.code.git import (
    GitError,
    GitNotFoundError,
    SyncResult,
    git_version,
    last_sync,
    ls_remote,
    mirror_path,
    resolve_commit,
    sync_mirror,
)
from firstline.connectors.code.guarded import CodeLimits
from firstline.connectors.code.localgit import LocalGitCodeReader


def catalog_path(cfg: FirstlineConfig) -> Path:
    return cfg.context_pack / REPOS_FILE


def open_code_reader(cfg: FirstlineConfig, *, redaction_secret: bytes) -> LocalGitCodeReader | None:
    """The reader over the local mirrors, or None when the pack has no `repos.yaml`."""
    path = catalog_path(cfg)
    if not path.is_file():
        return None
    return LocalGitCodeReader(
        RepoCatalog.load(path),
        mirror_dir=cfg.code.mirror_path(cfg.store_path),
        redaction_secret=redaction_secret,
        limits=CodeLimits(search_timeout_s=cfg.code.search_timeout_seconds),
    )


def sync_repos(cfg: FirstlineConfig, only: str | None = None) -> list[SyncResult]:
    """Fetch every catalog repo (or just `only`) into its mirror; never pushes."""
    catalog = RepoCatalog.load(catalog_path(cfg))
    specs = [catalog.get(only)] if only is not None else list(catalog.repos)
    mirror_dir = cfg.code.mirror_path(cfg.store_path)
    return [
        sync_mirror(
            spec,
            mirror_dir,
            credentials=cfg.code.credentials,
            timeout_s=cfg.code.fetch_timeout_seconds,
        )
        for spec in specs
    ]


@dataclass
class DoctorReport:
    lines: list[str] = field(default_factory=list[str])
    warnings: list[str] = field(default_factory=list[str])
    errors: list[str] = field(default_factory=list[str])


MIN_GIT_VERSION = (2, 32)  # GIT_CONFIG_GLOBAL / GIT_CONFIG_NOSYSTEM isolation
STALE_SYNC = timedelta(hours=48)
_SYNC_HINT = "(run: firstline code sync)"


def doctor_report(cfg: FirstlineConfig, *, offline: bool) -> DoctorReport:
    report = DoctorReport()
    path = catalog_path(cfg)
    if not path.is_file():
        report.lines.append("code: no repos.yaml in context pack (code reading off)")
        return report
    _check_git_version(report)
    try:
        catalog = RepoCatalog.load(path)
    except ConfigError as exc:
        report.errors.append(f"repos.yaml: {exc}")
        return report
    mirror_dir = cfg.code.mirror_path(cfg.store_path)
    report.lines.append(f"code: {len(catalog.repos)} repo(s), mirrors in {mirror_dir}")
    now = datetime.now(UTC)
    for spec in catalog.repos:
        label = f"code repo {spec.name}"
        _check_mirror(report, label, spec, mirror_path(mirror_dir, spec.name), now)
        if offline:
            continue
        try:
            ls_remote(spec, credentials=cfg.code.credentials, timeout_s=30)
            report.lines.append(f"{label}: remote reachable")
        except (GitError, ConfigError) as exc:
            report.errors.append(f"{label}: remote check failed: {str(exc)[:200]}")
    return report


def _check_git_version(report: DoctorReport) -> None:
    try:
        version = git_version()
    except GitNotFoundError:
        report.errors.append("code: git executable not found")
        return
    except GitError as exc:
        report.errors.append(f"code: git version check failed: {str(exc)[:200]}")
        return
    if version is None:
        report.warnings.append("code: could not read the git version")
        return
    shown = f"{version[0]}.{version[1]}"
    if version < MIN_GIT_VERSION:
        report.errors.append(f"code: git {shown} is too old (need >= 2.32 for config isolation)")
    else:
        report.lines.append(f"code: git {shown}")


def _check_mirror(
    report: DoctorReport, label: str, spec: RepoSpec, git_dir: Path, now: datetime
) -> None:
    """The mirror's commit and last sync; warnings when missing, broken or stale."""
    if not (git_dir / "HEAD").exists():
        report.warnings.append(f"{label}: not synced yet {_SYNC_HINT}")
        return
    try:
        sha = resolve_commit(git_dir, spec.default_branch, 30)
    except GitError as exc:
        report.warnings.append(f"{label}: mirror unreadable: {str(exc)[:200]} {_SYNC_HINT}")
        return
    if sha is None:
        report.warnings.append(
            f"{label}: mirror present but branch {spec.default_branch!r} missing {_SYNC_HINT}"
        )
        return
    synced = last_sync(git_dir)
    if synced is None:
        report.lines.append(f"{label}: mirror at {sha[:12]}, last sync time unknown")
        return
    age = _age(now - synced)
    report.lines.append(f"{label}: mirror at {sha[:12]}, synced {age} ago")
    if now - synced > STALE_SYNC:
        report.warnings.append(f"{label}: last sync {age} ago {_SYNC_HINT}")


def _age(delta: timedelta) -> str:
    """`42m`, `3h` (under 48 hours) or `2d`."""
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 48 * 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"
