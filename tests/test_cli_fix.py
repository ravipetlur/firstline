"""CLI and the fix lane: `run --stages` and the `fix` section of `doctor`."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import firstline.cli as cli
from firstline.cli import app

ROOT = Path(__file__).resolve().parents[1]
FORK_TOKEN = "FL_TEST_FORK_TOKEN"
MAYA_TOKEN = "FL_TEST_UI_MAYA"
BASE_ENV: dict[str, str | None] = {
    "ANTHROPIC_API_KEY": "sk-test",
    "JIRA_TOKEN": "t",
    "SLACK_TOKEN": None,
    FORK_TOKEN: None,
    MAYA_TOKEN: "maya-login",
}
IMAGE = "registry.example.com/acme-api-test:1"

CONFIG = """llm:
  provider: anthropic
  model: claude-opus-5-5
sources:
  - type: jira
    site: https://example-support.atlassian.net
    email: bot@example.com
    token: env:JIRA_TOKEN
    projects: [SUP]
    bot_account_ids: ["firstline-bot"]
context_pack: ./pack
store_path: firstline.db
lanes:
  investigate:
    enabled: true
  fix:
    enabled: {enabled}
    approvers: [maya]
    github:
      fork_token: env:{fork}
autonomy:
  draft_pr: "{draft_pr}"  # quoted: YAML reads a bare off as false
ui:
  users:
    maya: env:{maya}
code_agent:
  backend: claude_sdk  # the key and SDK checks below are the SDK backend's
"""

REPOS_YAML = """repos:
  - name: acme-api
    url: {url}
    fix:
      github: acme/acme-api
      fork: firstline-bot/acme-api
      image: {image}
      test_command: [pytest, -q]
  - name: docs-site
    url: {url}
"""


def _config(tmp_path: Path, *, enabled: bool = True, draft_pr: str = "shadow") -> Path:
    pack = tmp_path / "pack"
    shutil.copytree(ROOT / "context-packs" / "example-saas", pack)
    repo = tmp_path / "repo"
    repo.mkdir()
    (pack / "repos.yaml").write_text(REPOS_YAML.format(url=repo.as_uri(), image=IMAGE))
    path = tmp_path / "firstline.yaml"
    path.write_text(
        CONFIG.format(
            enabled="true" if enabled else "false",
            draft_pr=draft_pr,
            fork=FORK_TOKEN,
            maya=MAYA_TOKEN,
        )
    )
    return path


def _invoke(*args: str, **env: str | None) -> tuple[int, str]:
    result = CliRunner().invoke(app, list(args), env={**BASE_ENV, **env})
    return result.exit_code, result.output


def _patch_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    import firstline.agents.claude_sdk as sdk

    monkeypatch.setattr(sdk, "self_test_output_rewrite", lambda: True, raising=False)
    monkeypatch.setattr(sdk, "canary_self_test", lambda: True, raising=False)
    monkeypatch.setattr(sdk, "managed_settings_sources", lambda: [], raising=False)


class StubRunner:
    def __init__(self, problem: str | None = None, missing: frozenset[str] = frozenset()) -> None:
        self.problem = problem
        self.missing = missing
        self.calls: list[str] = []

    def runtime_problem(self) -> str | None:
        self.calls.append("runtime")
        return self.problem

    def missing_image(self, repo: str) -> bool:
        self.calls.append(f"image:{repo}")
        return repo in self.missing


def _patch_runner(monkeypatch: pytest.MonkeyPatch, runner: StubRunner) -> list[Any]:
    built: list[Any] = []

    def make(cfg: Any, fix_repos: Any) -> StubRunner:
        built.append(dict(fix_repos))
        return runner

    monkeypatch.setattr(cli, "fix_test_runner", make)
    return built


class StubHost:
    def __init__(self, results: dict[str, list[tuple[str, str]]]) -> None:
        self.results = results
        self.asked: list[tuple[str, str, bool]] = []

    def doctor(self, upstream: str, fork: str, private_check: bool = True) -> list[Any]:
        self.asked.append((upstream, fork, private_check))
        return list(self.results.get(upstream, []))


def _patch_host(monkeypatch: pytest.MonkeyPatch, host: StubHost) -> None:
    from firstline.connectors.github.code import GitHubCodeHost

    def from_config(cls: Any, cfg: Any, real: Any, *, fix_repos: Any) -> StubHost:
        cfg.fork_token.resolve("fix.github fork token")  # as the real one does
        return host

    monkeypatch.setattr(GitHubCodeHost, "from_config", classmethod(from_config))


def _online(monkeypatch: pytest.MonkeyPatch) -> None:
    """Online doctor without the network: the source and code checks answer locally."""
    import firstline.connectors.code.admin as code_admin

    monkeypatch.setattr(cli, "_capability", lambda src: "ok")
    monkeypatch.setattr(code_admin, "ls_remote", lambda spec, **kw: "0" * 40)


# -- run --stages ---------------------------------------------------------------------------


class StubApp:
    def __init__(self) -> None:
        self.closed = False
        self.idle_runs = 0

    def run_until_idle(self) -> int:
        self.idle_runs += 1
        return 0

    def close(self) -> None:
        self.closed = True


def _patch_build(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def build(cfg: Any, **kwargs: Any) -> StubApp:
        seen.append(kwargs)
        return StubApp()

    monkeypatch.setattr(cli, "build_app", build)
    return seen


def test_run_stages_option_validates_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(tmp_path, enabled=False)
    seen = _patch_build(monkeypatch)
    for bad in ("fix_spec,deploy", "", " , ", "Triage"):
        code, out = _invoke("run", "--config", str(cfg), "--once", "--stages", bad)
        assert code == 2, (bad, out)
        assert "error: --stages" in out
        assert "triage, investigate, fix_spec, fix_build, fix_pr" in out
    assert seen == []  # nothing was built

    code, out = _invoke(
        "run", "--config", str(cfg), "--once", "--stages", "fix_spec, fix_build,fix_pr"
    )
    assert code == 0, out
    assert seen[-1]["stages"] == frozenset({"fix_spec", "fix_build", "fix_pr"})
    assert "run: stages fix_spec,fix_build,fix_pr" in out

    code, out = _invoke("run", "--config", str(cfg), "--once")
    assert code == 0, out
    assert seen[-1]["stages"] is None  # default: every stage


@pytest.mark.parametrize(("stages", "polls"), [(None, True), ("fix_build", False)])
def test_run_loop_polls_intake_only_for_triage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stages: str | None, polls: bool
) -> None:
    cfg = _config(tmp_path, enabled=False)

    class Intake:
        polled = 0

        def poll_once(self) -> int:
            Intake.polled += 1
            return 0

    class LoopApp(StubApp):
        intake = [Intake()]

        def drain(self) -> int:
            return 0

    monkeypatch.setattr(cli, "build_app", lambda cfg, **kw: LoopApp())

    def stop(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", stop)
    args = ["run", "--config", str(cfg)] + (["--stages", stages] if stages else [])
    code, out = _invoke(*args)
    assert code == 0, out
    assert (Intake.polled > 0) is polls


# -- doctor ---------------------------------------------------------------------------------


def test_doctor_fix_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch)
    runner = StubRunner()
    _patch_runner(monkeypatch, runner)
    code, out = _invoke("doctor", "--config", str(_config(tmp_path, enabled=False)), "--offline")
    assert code == 0, out
    assert "fix: off" in out
    assert runner.calls == []


def test_doctor_fix_ok_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch)
    runner = StubRunner()
    built = _patch_runner(monkeypatch, runner)
    code, out = _invoke("doctor", "--config", str(_config(tmp_path)), "--offline")
    assert code == 0, out
    assert "fix: on (model=claude-opus-5-5 effort=high" in out
    assert "fix: Anthropic key set (ANTHROPIC_API_KEY)" in out
    assert "fix: pricing present for claude-opus-5-5" in out
    assert "fix: draft_pr is shadow" in out
    assert f"fix: approver maya: login token set ({MAYA_TOKEN})" in out
    assert "fix: 1 fix repo(s): acme-api" in out
    assert "fix: container runtime docker answers" in out
    assert f"fix: repo acme-api: test image {IMAGE} present" in out
    assert "fix: github checks skipped (--offline)" in out
    # Shadow never opens a PR: a missing GitHub token is a warning, not an error.
    assert f"warning: fix: github: missing env var {FORK_TOKEN}" in out
    assert runner.calls == ["runtime", "image:acme-api"]
    assert list(built[0]) == ["acme-api"]


def test_doctor_fix_missing_image_and_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sdk(monkeypatch)
    cfg = _config(tmp_path)

    down = StubRunner(problem="docker did not respond")
    _patch_runner(monkeypatch, down)
    code, out = _invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert "error: fix: container runtime: docker did not respond" in out
    # The runtime first: an image check against a runtime that is down says nothing.
    assert down.calls == ["runtime"]
    assert "test image" not in out

    missing = StubRunner(missing=frozenset({"acme-api"}))
    _patch_runner(monkeypatch, missing)
    code, out = _invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert (
        f"error: fix: repo acme-api: test image {IMAGE} is not present"
        " (build or load it; Firstline never pulls)"
    ) in out
    assert missing.calls == ["runtime", "image:acme-api"]


def test_doctor_fix_approver_without_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    cfg = _config(tmp_path)
    code, out = _invoke("doctor", "--config", str(cfg), "--offline", **{MAYA_TOKEN: None})
    assert code == 1, out
    assert (
        f"error: fix: approver maya has no login token (set {MAYA_TOKEN}; ui.users.maya)"
    ) in out

    code, out = _invoke("doctor", "--config", str(cfg), "--offline", **{MAYA_TOKEN: "  "})
    assert code == 1, out
    assert f"error: fix: approver maya: login token {MAYA_TOKEN} is empty" in out


def test_doctor_fix_key_and_pricing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    cfg = _config(tmp_path)
    cfg.write_text(
        cfg.read_text().replace(
            "    approvers: [maya]\n",
            "    approvers: [maya]\n    api_key: env:FL_TEST_FIX_KEY\n    model: no-such-model\n",
        )
    )
    code, out = _invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 1, out
    assert (
        "error: fix: needs an Anthropic key (set FL_TEST_FIX_KEY; the lane uses Claude even"
        " when llm.provider is anthropic)"
    ) in out
    assert "error: fix: pricing:" in out and "no-such-model" in out


def test_doctor_fix_draft_pr_off_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    code, out = _invoke("doctor", "--config", str(_config(tmp_path, draft_pr="off")), "--offline")
    assert code == 0, out
    assert "warning: fix: draft_pr is off: the lane drafts no fix specs" in out


def test_doctor_fix_github_checks_online(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    _online(monkeypatch)
    host = StubHost(
        {
            "acme/acme-api": [
                ("ok", "fork token can push to the fork"),
                ("warn", "cannot read the fork-PR secrets setting; check it by hand"),
                ("error", "fork parent is not acme/acme-api"),
            ]
        }
    )
    _patch_host(monkeypatch, host)
    cfg = _config(tmp_path, draft_pr="suggest")
    code, out = _invoke("doctor", "--config", str(cfg), **{FORK_TOKEN: "ghp-test"})
    assert code == 1, out
    assert host.asked == [("acme/acme-api", "firstline-bot/acme-api", True)]
    assert "fix: repo acme-api: github: fork token can push to the fork" in out
    assert (
        "warning: fix: repo acme-api: github: cannot read the fork-PR secrets setting;"
        " check it by hand"
    ) in out
    assert "error: fix: repo acme-api: github: fork parent is not acme/acme-api" in out
    assert "fix: draft_pr is suggest" in out


def test_doctor_fix_github_token_needed_above_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    _online(monkeypatch)
    host = StubHost({})
    _patch_host(monkeypatch, host)
    code, out = _invoke("doctor", "--config", str(_config(tmp_path, draft_pr="suggest")))
    assert code == 1, out
    assert f"error: fix: github: missing env var {FORK_TOKEN}" in out
    assert host.asked == []  # no token, no GitHub calls

    code, out = _invoke("doctor", "--config", str(_config(tmp_path / "shadow")))
    assert code == 0, out
    assert f"warning: fix: github: missing env var {FORK_TOKEN}" in out


def test_run_stages_notice_when_only_fix_stages_and_the_lane_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = _config(tmp_path / "off", enabled=False)
    _patch_build(monkeypatch)
    code, out = _invoke("run", "--config", str(off), "--once", "--stages", "fix_build,fix_pr")
    assert code == 0, out
    assert "notice: lanes.fix is off: this process runs no fix job" in out

    code, out = _invoke("run", "--config", str(off), "--once", "--stages", "triage,fix_build")
    assert code == 0, out
    assert "notice:" not in out  # it has triage to work

    on = _config(tmp_path / "on")
    code, out = _invoke("run", "--config", str(on), "--once", "--stages", "fix_build,fix_pr")
    assert code == 0, out
    assert "notice:" not in out


def test_doctor_fix_warns_when_only_investigate_has_its_own_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    cfg = _config(tmp_path)
    text = cfg.read_text().replace(
        "  investigate:\n    enabled: true\n",
        "  investigate:\n    enabled: true\n    api_key: env:FL_TEST_INVESTIGATE_KEY\n",
    )
    cfg.write_text(text)
    env = {"FL_TEST_INVESTIGATE_KEY": "inv-key"}
    code, out = _invoke("doctor", "--config", str(cfg), "--offline", **env)
    assert code == 0, out
    assert (
        "warning: fix: lanes.investigate.api_key is set but lanes.fix.api_key is not: the fix"
        " lane uses ANTHROPIC_API_KEY, which may belong to another organization"
        " (set lanes.fix.api_key)"
    ) in out

    cfg.write_text(
        text.replace("    approvers: [maya]\n", "    approvers: [maya]\n    api_key: env:FL_FIX\n")
    )
    code, out = _invoke("doctor", "--config", str(cfg), "--offline", FL_FIX="fix-key", **env)
    assert code == 0, out
    assert "lanes.fix.api_key is not" not in out


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://github.com/acme/acme-api.git", True),
        ("https://github.com/Acme/ACME-api", True),
        ("git@github.com:acme/acme-api.git", True),
        ("ssh://git@github.com/acme/acme-api.git", True),
        ("https://github.com/acme/acme-web.git", False),
        ("git@github.com:other/acme-api.git", False),
    ],
)
def test_doctor_fix_mirror_url_must_match_fix_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, ok: bool
) -> None:
    """The mirror is what the agent reads and what the PR's parent commit comes from: it
    must be the repo the PR opens on."""
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    cfg = _config(tmp_path)
    repos = tmp_path / "pack" / "repos.yaml"
    repos.write_text(REPOS_YAML.format(url=url, image=IMAGE))
    code, out = _invoke("doctor", "--config", str(cfg), "--offline")
    line = f"fix: repo acme-api: mirror url {url} does not match fix.github acme/acme-api"
    if ok:
        assert f"error: {line}" not in out
        assert "fix: repo acme-api: mirror url matches fix.github acme/acme-api" in out
    else:
        assert code == 1, out
        assert f"error: {line}" in out


def test_doctor_fix_mirror_on_a_local_path_is_not_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    code, out = _invoke("doctor", "--config", str(_config(tmp_path)), "--offline")
    assert code == 0, out
    assert (
        "fix: repo acme-api: mirror url is a local path; check it is a copy of acme/acme-api"
    ) in out


def test_doctor_fix_draft_pr_auto_below_the_bar_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sdk(monkeypatch)
    _patch_runner(monkeypatch, StubRunner())
    cfg = _config(tmp_path, draft_pr="auto")
    code, out = _invoke("doctor", "--config", str(cfg), "--offline", **{FORK_TOKEN: "ghp-test"})
    assert code == 1, out
    assert (
        "error: fix: draft_pr is auto but below the agreement bar"
        " (0 reviews, lower bound 0.0%, bar 95%): it will act as suggest"
    ) in out
    assert "fix: draft_pr is suggest (an approver opens each draft pull request" in out
    assert "  draft_pr            auto        -         suggest" in out


def test_doctor_fix_local_backend_has_no_sdk_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_runner(monkeypatch, StubRunner())
    cfg = _config(tmp_path)
    cfg.write_text(cfg.read_text().replace("backend: claude_sdk", "backend: local"))
    code, out = _invoke("doctor", "--config", str(cfg), "--offline")
    assert code == 0, out
    assert "code agent: backend=local provider=anthropic models: investigate=" in out
    assert ", fix=" in out
    assert "fix: Anthropic key set" not in out and "fix: pricing present" not in out
    assert "code agent: pricing present for" in out
