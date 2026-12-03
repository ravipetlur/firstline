"""build_app and the fix lane: what it wires when the lane is on, and that it wires nothing,
and resolves no GitHub token, otherwise."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from firstline.app import build_app, sdk_key_ref
from firstline.autonomy import Mode
from firstline.config import ConfigError, FirstlineConfig
from firstline.llm.fake import FakeProvider
from firstline.ports.codehost import Change, OpenedPr, PullRequestDraft

ROOT = Path(__file__).resolve().parents[1]
FORK_TOKEN = "FL_TEST_FORK_TOKEN"
MAYA_TOKEN = "FL_TEST_UI_MAYA"
CLAUDE_SDK = {"backend": "claude_sdk"}  # the lane keys are the SDK backend's
REPOS_YAML = """repos:
  - name: acme-api
    url: {url}
    match: {{keywords: [webhook]}}
    fix:
      github: acme/acme-api
      fork: firstline-bot/acme-api
      image: registry.example.com/acme-api-test:1
      test_command: [pytest, -q]
  - name: docs-site
    url: {url}
"""


def _cfg(
    tmp_path: Path,
    *,
    enabled: bool = True,
    draft_pr: str = "shadow",
    fix: dict[str, Any] | None = None,
    repos_yaml: bool = True,
    code_agent: dict[str, Any] | None = None,
) -> FirstlineConfig:
    pack = tmp_path / "pack"
    shutil.copytree(ROOT / "context-packs" / "example-saas", pack)
    repo = tmp_path / "repo"
    repo.mkdir()
    if repos_yaml:
        (pack / "repos.yaml").write_text(REPOS_YAML.format(url=repo.as_uri()))
    else:
        (pack / "repos.yaml").unlink()
    raw: dict[str, Any] = {
        "llm": {"provider": "anthropic", "model": "claude-opus-5-5"},
        "sources": [],
        "context_pack": str(pack),
        "store_path": str(tmp_path / "f.db"),
        "lanes": {
            "investigate": {"enabled": True},
            "fix": {
                "enabled": enabled,
                "approvers": ["maya"],
                "github": {"fork_token": f"env:{FORK_TOKEN}"},
                **(fix or {}),
            },
        },
        "ui": {"users": {"maya": f"env:{MAYA_TOKEN}"}},
        "autonomy": {"draft_pr": draft_pr},
        **({"code_agent": code_agent} if code_agent is not None else {}),
    }
    return FirstlineConfig.model_validate(raw)


class RecordingHost:
    def __init__(self) -> None:
        self.found: list[str] = []

    def find_pr(self, draft: PullRequestDraft) -> OpenedPr | None:
        self.found.append(draft.branch)
        return None

    def open_draft_pr(self, draft: PullRequestDraft) -> OpenedPr:
        raise AssertionError("not opened in these tests")


def _draft() -> PullRequestDraft:
    return PullRequestDraft(
        repo="acme-api",
        upstream="acme/acme-api",
        fork="firstline-bot/acme-api",
        base_branch="main",
        branch="firstline/sup-1-run00001",
        title="Keep the retry counter",
        body="body",
        change=Change(repo="acme-api", base_commit="c" * 40, files=[]),
        marker="firstline-run:run-1",
    )


def _no_github(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """GitHubCodeHost.from_config records its calls (and never resolves a token)."""
    from firstline.connectors.github.code import GitHubCodeHost

    calls: list[Any] = []
    host = RecordingHost()

    def from_config(cls: Any, cfg: Any, real: Any, *, fix_repos: Any) -> RecordingHost:
        calls.append((cfg, real, dict(fix_repos)))
        return host

    monkeypatch.setattr(GitHubCodeHost, "from_config", classmethod(from_config))
    return calls


def test_build_app_wires_fix_parts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from firstline.agents.fake import FakeCodeAgent
    from firstline.connectors.code.catalog import RepoCatalog
    from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
    from firstline.connectors.code.guarded import CodeLimits
    from firstline.connectors.container_fake import FakeTestRunner

    monkeypatch.delenv(FORK_TOKEN, raising=False)  # tokens resolve on first use only
    calls = _no_github(monkeypatch)
    cfg = _cfg(tmp_path, draft_pr="suggest", fix={"max_concurrent": 2})
    # The pack's catalog over in-memory repos.
    catalog = RepoCatalog.load(cfg.context_pack / "repos.yaml")
    reader = FakeCodeReader(
        [FakeRepo(spec=s, files={"a.py": "x\n"}, commit="c" * 40) for s in catalog.repos],
        limits=CodeLimits(max_file_bytes=1234),
    )
    inv_agent, fix_agent = FakeCodeAgent({}), FakeCodeAgent({})
    runner = FakeTestRunner({})
    app = build_app(
        cfg,
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        code_agent=inv_agent,
        code_reader=reader,
        fix_agent=fix_agent,
        test_runner=runner,
    )
    try:
        assert app.fix_spec is not None and app.fix_build is not None and app.fixes is not None
        # The worker runs the three fix stages, capped by the lane's max_concurrent.
        worker = app.worker
        assert worker._fix_spec is app.fix_spec
        assert worker._fix_build is app.fix_build
        assert worker._fixes is app.fixes
        assert worker._stage_limits == {
            "investigate": 1,
            "fix_spec": 2,
            "fix_build": 2,
            "fix_pr": 1,
        }
        # The fix lane's own agent; investigate keeps its own.
        assert app.fix_spec._agent is fix_agent and app.fix_build._agent is fix_agent
        assert app.investigate is not None and app.investigate._agent is inv_agent
        # Both jobs work over the code reader; the build gets the injected runner and the
        # reader's file size cap for binary files in test trees.
        assert app.fix_spec._exporter is reader and app.fix_spec._real is reader
        assert app.fix_build._exporter is reader and app.fix_build._real is reader
        assert app.fix_build._runner is runner
        assert app.fix_build._max_binary_bytes == 1234
        assert set(app.fix_spec._repos) == {"acme-api", "docs-site"}
        # The configured draft_pr mode; the output scrub's hosts are the worker's.
        assert app.fix_spec._draft_pr_mode is Mode.SUGGEST
        assert app.fix_spec._allowed_hosts == worker._allowed_hosts
        assert app.writeback._allowed_hosts == worker._allowed_hosts
        # Writeback gets the code host, the fix repos, the store and the approvers.
        wb = app.writeback
        assert set(wb._fix_repos) == {"acme-api"}
        assert wb._fixes is not None and wb._fixes is not app.fixes  # its own connection
        assert wb._approvers == frozenset({"maya"})
        # The code host is built on first use, never at startup.
        assert wb._code_host is not None
        assert calls == []
        assert wb._code_host.find_pr(_draft()) is None
        assert wb._code_host.find_pr(_draft()) is None
        assert len(calls) == 1
        _, real, fix_repos = calls[0]
        assert real is reader
        assert set(fix_repos) == {"acme-api"}
    finally:
        app.close()


def test_lazy_code_host_without_its_token_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR that leaves shadow builds the real host then. A token that does not resolve sent
    nothing and is retryable: the built change waits (30 minutes on) for the token and a
    restart, rather than failing a paid-for, approved build."""
    from datetime import timedelta

    from firstline.agents.fake import FakeCodeAgent
    from firstline.clock import utcnow
    from firstline.connectors.base import RetryableError
    from firstline.ports.codehost import NotSentError

    monkeypatch.delenv(FORK_TOKEN, raising=False)
    app = build_app(
        _cfg(tmp_path, draft_pr="auto"),
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        code_agent=FakeCodeAgent({}),
        fix_agent=FakeCodeAgent({}),
    )
    try:
        host = app.writeback._code_host
        assert host is not None
        before = utcnow()
        with pytest.raises(RetryableError, match=FORK_TOKEN) as found:
            host.find_pr(_draft())
        after = utcnow()
        retry_at = found.value.retry_at
        assert retry_at is not None
        assert before + timedelta(minutes=30) <= retry_at <= after + timedelta(minutes=30)
        with pytest.raises(NotSentError, match=FORK_TOKEN) as opened:
            host.open_draft_pr(_draft())
        assert opened.value.retryable is True
    finally:
        app.close()


def test_build_app_default_fix_parts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from firstline.agents.claude_sdk import ClaudeSdkAgent
    from firstline.agents.fake import FakeCodeAgent
    from firstline.connectors.container import ContainerTestRunner

    monkeypatch.delenv(FORK_TOKEN, raising=False)
    monkeypatch.setenv("FL_TEST_FIX_KEY", "fix-key")
    calls = _no_github(monkeypatch)
    cfg = _cfg(tmp_path, fix={"api_key": "env:FL_TEST_FIX_KEY"}, code_agent=CLAUDE_SDK)
    app = build_app(
        cfg,
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        code_agent=FakeCodeAgent({}),
    )
    try:
        assert app.fix_spec is not None and app.fix_build is not None
        agent = app.fix_spec._agent
        assert isinstance(agent, ClaudeSdkAgent)
        assert agent._api_key == "fix-key"  # the fix lane's own key
        assert app.fix_build._agent is agent
        assert isinstance(app.fix_build._runner, ContainerTestRunner)
        assert calls == []  # the code host waits for a PR that leaves shadow
    finally:
        app.close()


def test_build_app_fix_agent_needs_its_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from firstline.agents.fake import FakeCodeAgent

    monkeypatch.delenv("FL_TEST_FIX_KEY", raising=False)
    cfg = _cfg(tmp_path, fix={"api_key": "env:FL_TEST_FIX_KEY"}, code_agent=CLAUDE_SDK)
    with pytest.raises(ConfigError, match="FL_TEST_FIX_KEY"):
        build_app(
            cfg,
            provider=FakeProvider({}),
            sources={},
            redaction_secret=b"k",
            code_agent=FakeCodeAgent({}),
        )
    assert not (tmp_path / "f.db").exists()  # checked before any database opens


def test_build_app_fix_needs_a_repo_catalog(tmp_path: Path) -> None:
    from firstline.agents.fake import FakeCodeAgent

    with pytest.raises(ConfigError, match="lanes.fix"):
        build_app(
            _cfg(tmp_path, repos_yaml=False),
            provider=FakeProvider({}),
            sources={},
            redaction_secret=b"k",
            code_agent=FakeCodeAgent({}),
            fix_agent=FakeCodeAgent({}),
        )
    assert not (tmp_path / "f.db").exists()


def test_build_app_fix_unpriced_model(tmp_path: Path) -> None:
    from firstline.agents.fake import FakeCodeAgent

    with pytest.raises(ConfigError, match="lanes.fix"):
        build_app(
            _cfg(tmp_path, fix={"model": "no-such-model"}),
            provider=FakeProvider({}),
            sources={},
            redaction_secret=b"k",
            code_agent=FakeCodeAgent({}),
            fix_agent=FakeCodeAgent({}),
        )


def test_fix_disabled_wires_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from firstline.agents.fake import FakeCodeAgent
    from firstline.connectors import container

    calls = _no_github(monkeypatch)

    def no_runner(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no container runner when the lane is off")

    monkeypatch.setattr(container, "ContainerTestRunner", no_runner)
    app = build_app(
        _cfg(tmp_path, enabled=False),
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        code_agent=FakeCodeAgent({}),
    )
    try:
        assert app.fix_spec is None and app.fix_build is None and app.fixes is None
        assert app.worker._fix_spec is None and app.worker._fix_build is None
        assert app.worker._fixes is None
        wb = app.writeback
        assert wb._code_host is None and wb._fixes is None
        assert dict(wb._fix_repos) == {} and wb._approvers == frozenset()
        assert calls == []
    finally:
        app.close()


@pytest.mark.parametrize("enabled", [True, False])
def test_build_app_passes_stages_to_the_worker(tmp_path: Path, enabled: bool) -> None:
    from firstline.agents.fake import FakeCodeAgent
    from firstline.connectors.container_fake import FakeTestRunner

    stages = frozenset({"fix_spec", "fix_build", "fix_pr"})
    app = build_app(
        _cfg(tmp_path, enabled=enabled),
        provider=FakeProvider({}),
        sources={},
        redaction_secret=b"k",
        code_agent=FakeCodeAgent({}),
        fix_agent=FakeCodeAgent({}),
        test_runner=FakeTestRunner({}),
        stages=stages,
    )
    try:
        # With the lane off, build and PR jobs wait in the queue rather than being dropped.
        assert app.worker._stages == (stages if enabled else frozenset({"fix_spec"}))
        assert app.stages == stages
        assert app.polls_intake is False  # intake feeds triage, which this process skips
    finally:
        app.close()


@pytest.mark.parametrize(
    ("provider", "llm_key", "fix_key", "expected"),
    [
        ("anthropic", None, None, "env:ANTHROPIC_API_KEY"),
        ("anthropic", "env:MAIN_KEY", None, "env:MAIN_KEY"),
        ("openai", None, None, "env:ANTHROPIC_API_KEY"),
        ("anthropic", "env:MAIN_KEY", "env:FIX_KEY", "env:FIX_KEY"),
        ("openai", None, "env:FIX_KEY", "env:FIX_KEY"),
    ],
)
def test_sdk_key_ref_prefers_the_fix_lane_key(
    provider: str, llm_key: str | None, fix_key: str | None, expected: str
) -> None:
    raw: dict[str, object] = {
        "llm": {"provider": provider, **({"api_key": llm_key} if llm_key else {})},
        "sources": [],
        "context_pack": "pack",
        "lanes": {
            "investigate": {"api_key": "env:INVESTIGATE_KEY"},
            "fix": {"api_key": fix_key} if fix_key else {},
        },
        "code_agent": {"backend": "claude_sdk"},
    }
    assert sdk_key_ref(FirstlineConfig.model_validate(raw), "fix") == expected
