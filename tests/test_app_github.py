"""build_app wiring for a GitHub source: reader without a writer, nothing posted."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from contract.github_api import REPO, REPO2, make_cfg, make_router

from firstline.app import App, _default_sources, build_app, resolve_paths  # pyright: ignore[reportPrivateUsage]
from firstline.autonomy import ActionKind, Mode
from firstline.clock import utcnow
from firstline.config import FirstlineConfig, load_config
from firstline.connectors.fake import FakeNotifier, FakeTicketSource
from firstline.connectors.github.issues import GitHubIssuesReader
from firstline.llm.fake import FakeProvider

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "firstline.example.yaml"


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_synthetic")


def _script(tmp_path: Path) -> Path:
    def triage(key: str, route: str, priority: str) -> dict[str, Any]:
        return {
            "prompt": "triage",
            "case": key,
            "response": {
                "parsed": {
                    "route": route,
                    "priority": priority,
                    "labels": ["synthetic"],
                    "confidence": 0.9,
                    "rationale": "Scripted.",
                },
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        }

    def assist(key: str) -> dict[str, Any]:
        return {
            "prompt": "assist",
            "case": key,
            "response": {
                "parsed": {
                    "summary": "A short synthetic summary of the issue.",
                    "next_steps": ["Look at the docs build."],
                    "questions_for_customer": [],
                },
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        }

    entries = [
        triage(f"{REPO}#7", "bug", "p2"),
        triage(f"{REPO}#8", "support", "p3"),
        triage(f"{REPO2}#3", "support", "p3"),
        assist(f"{REPO}#8"),
        assist(f"{REPO2}#3"),
    ]
    path = tmp_path / "script.yaml"
    path.write_text(yaml.safe_dump(entries), encoding="utf-8")
    return path


def _cfg(tmp_path: Path, **gh: object) -> FirstlineConfig:
    cfg = resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)
    return cfg.model_copy(
        update={
            "sources": [make_cfg(**gh)],
            "store_path": tmp_path / "f.db",
            "autonomy": {
                **cfg.autonomy,
                ActionKind.INTERNAL_NOTE: Mode.AUTO,
                ActionKind.SLACK_MESSAGE: Mode.AUTO,
            },
        }
    )


def _build(
    tmp_path: Path, cfg: FirstlineConfig, *, backfill: bool = False
) -> tuple[App, FakeNotifier]:
    notifier = FakeNotifier()
    app = build_app(
        cfg,
        provider=FakeProvider.from_yaml(_script(tmp_path)),
        notifier=notifier,
        redaction_secret=b"k",
        backfill=backfill,
    )
    return app, notifier


def test_default_sources_build_reader_without_writer(tmp_path: Path) -> None:
    reader, writer = _default_sources(_cfg(tmp_path))["github"]
    assert isinstance(reader, GitHubIssuesReader)
    assert writer is None


def test_auto_mode_posts_nothing_to_github(tmp_path: Path) -> None:
    with make_router() as router:
        app, notifier = _build(tmp_path, _cfg(tmp_path), backfill=True)
        try:
            app.run_until_idle()
            calls = list(router.calls)
            rows = app.conn.execute("SELECT kind, key, outcome FROM outbox").fetchall()
        finally:
            app.close()
    assert calls
    assert all(c.request.method == "GET" and c.request.url.host == "api.github.com" for c in calls)
    notes = [r for r in rows if r["kind"] == "internal_note"]
    assert notes
    assert {r["outcome"] for r in notes} == {"refused_unsupported"}
    slack = {r["key"]: r["outcome"] for r in rows if r["kind"] == "slack_message"}
    assert slack[f"{REPO}#7"] == "written"
    assert any(f"{REPO}#7" in m.text for _, m in notifier.sent)


def test_github_first_poll_uses_lookback(tmp_path: Path) -> None:
    with make_router() as router:
        app, _ = _build(tmp_path, _cfg(tmp_path, initial_lookback_hours=6))
        try:
            before = utcnow()
            for i in app.intake:
                i.poll_once()
            calls = [c for c in router.calls if c.request.url.path.endswith("/issues")]
        finally:
            app.close()
    assert calls
    since = datetime.fromisoformat(calls[0].request.url.params["since"].replace("Z", "+00:00"))
    assert abs(since - (before - timedelta(hours=6))) < timedelta(minutes=1)


def test_note_writer_for_github_rejected(tmp_path: Path) -> None:
    fake = FakeTicketSource([])
    with pytest.raises(ValueError):
        build_app(
            _cfg(tmp_path),
            provider=FakeProvider({}),
            sources={"github": (fake, fake)},
            notifier=FakeNotifier(),
            redaction_secret=b"k",
        )


def test_github_host_not_allowed_for_links(tmp_path: Path) -> None:
    gh_only, _ = _build(tmp_path, _cfg(tmp_path))
    try:
        assert gh_only.writeback._allowed_hosts == frozenset()  # pyright: ignore[reportPrivateUsage]
    finally:
        gh_only.close()

    jira = resolve_paths(load_config(EXAMPLE), EXAMPLE.parent).sources[0]
    both = _cfg(tmp_path).model_copy(
        update={"sources": [jira, make_cfg()], "store_path": tmp_path / "g.db"}
    )
    app, _ = _build(tmp_path, both)
    try:
        hosts = app.writeback._allowed_hosts  # pyright: ignore[reportPrivateUsage]
        assert hosts == frozenset({"example-support.atlassian.net"})
    finally:
        app.close()
