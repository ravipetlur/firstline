from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from contract.code_reader_contract import make_writable
from contract.code_repo import REPO, spec

from firstline.config import FixGitHubConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.code.catalog import FixRepoSpec
from firstline.connectors.code.fake import FakeCodeReader, FakeRepo
from firstline.connectors.code.guarded import CodeLimits
from firstline.connectors.github.code import GitHubCodeHost, SpliceError, splice
from firstline.engine.fix_rules import PathRules
from firstline.engine.fix_workspace import CleanMap, Workspace
from firstline.ports.codehost import (
    Change,
    FileChange,
    Hunk,
    NotSentError,
    OpenedPr,
    PullRequestDraft,
)

API = "https://api.github.com"
UP = "acme-org/web-app"
FORK = "firstline-bot/web-app"
SHA = "a" * 40
TREE = "b" * 40
NEW_COMMIT = "c" * 40
BRANCH = "firstline/sup-5-01234567"
MARKER = "<!-- firstline:fix:abc123 -->"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def H(start: int, old: list[str], new: list[str]) -> Hunk:
    return Hunk(start=start, old=old, new=new)


# -- splice ---------------------------------------------------------------------------


def test_splice_crlf_and_no_final_newline() -> None:
    real = b"alpha = 1\r\nbeta = 2\r\ngamma = 3"
    out = splice(
        real, [H(2, ["beta = 2"], ["beta = 20", "beta2 = 21"]), H(3, ["gamma = 3"], ["g"])]
    )
    assert out == b"alpha = 1\r\nbeta = 20\r\nbeta2 = 21\r\ng"


def test_splice_keeps_final_newline_and_appends() -> None:
    assert splice(b"a\nb\n", [H(3, [], ["c"])]) == b"a\nb\nc\n"
    assert splice(b"a\nb", [H(3, [], ["c"])]) == b"a\nb\nc"
    assert splice(b"a\r\nb\r\n", [H(1, [], ["z"])]) == b"z\r\na\r\nb\r\n"


def test_splice_untouched_lines_keep_original_bytes_and_bom() -> None:
    real = b"\xef\xbb\xbfx = 1\r\nbad = '\xff'\nmixed\r\r\nlast\n"
    out = splice(real, [H(4, ["last"], ["end"])])
    assert out.startswith(b"\xef\xbb\xbfx = 1\r\nbad = '\xff'\nmixed\r\r\n")
    assert out.endswith(b"end\r\n")  # added lines take the first line's ending
    # line 1 of a BOM file is never clean: refused
    with pytest.raises(SpliceError):
        splice(real, [H(1, ["x = 1"], ["x = 2"])])
    # an insert before line 1 keeps the BOM first
    assert splice(real, [H(1, [], ["z"])]).startswith(b"\xef\xbb\xbfz\r\nx = 1")


def test_splice_mismatch_raises() -> None:
    with pytest.raises(SpliceError):
        splice(b"a\nb\n", [H(1, ["zzz"], ["y"])])
    with pytest.raises(SpliceError):
        splice(b"a\nb\n", [H(2, ["b", "c"], ["y"])])
    with pytest.raises(SpliceError):
        splice(b"a\nb\n", [H(5, [], ["y"])])
    with pytest.raises(SpliceError):
        splice(b"a\nb\nc\n", [H(1, ["a", "b"], ["x"]), H(2, ["b"], ["y"])])  # overlap


def test_splice_refuses_replacement_char_lines() -> None:
    with pytest.raises(SpliceError):
        splice(b"ok\nbad = '\xff'\n", [H(2, ["bad = '\ufffd'"], ["x"])])


def test_splice_create() -> None:
    assert splice(b"", [H(1, [], ["one", "two"])]) == b"one\ntwo\n"


# -- host ----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORK_TOKEN", "synthetic-fork-token")
    monkeypatch.setenv("PR_TOKEN", "synthetic-pr-token")


@pytest.fixture(autouse=True)
def _writable(tmp_path: Path) -> Iterator[None]:
    yield
    make_writable(tmp_path)


def _reader(files: dict[str, bytes | str] | None = None, executable: set[str] | None = None):
    repo = FakeRepo(
        spec=spec("file:///fake/web-app.git"),
        files=files or {"src/app.py": "a = 1\nb = 2\n", "run.sh": "echo hi\n"},
        commit=SHA,
        executable=executable or set(),
    )
    return FakeCodeReader([repo], limits=CodeLimits())


def _cfg() -> FixGitHubConfig:
    return FixGitHubConfig(fork_token="env:FORK_TOKEN", pr_token="env:PR_TOKEN")


def _draft(files: list[FileChange] | None = None, *, repo: str = REPO) -> PullRequestDraft:
    files = files or [
        FileChange(path="src/app.py", action="modify", hunks=[H(2, ["b = 2"], ["b = 3"])])
    ]
    return PullRequestDraft(
        repo=REPO,
        upstream=UP,
        fork=FORK,
        base_branch="main",
        branch=BRANCH,
        title="Fix b",
        body=f"Body\n\n{MARKER}",
        change=Change(repo=repo, base_commit=SHA, files=files),
        marker=MARKER,
    )


def _spec(**kw: object) -> FixRepoSpec:
    return FixRepoSpec(
        github=UP,
        fork=FORK,
        image="img:1",
        test_command=("pytest",),
        **kw,  # type: ignore[arg-type]
    )


def _host(
    reader=None, *, clock: Callable[[], datetime] | None = None, **kw: object
) -> GitHubCodeHost:
    repos = {REPO: _spec(**kw)}
    extra = {} if clock is None else {"clock": clock}
    return GitHubCodeHost.from_config(_cfg(), reader or _reader(), fix_repos=repos, **extra)


def _stub(router: respx.MockRouter, *, ref_status: int = 201) -> None:
    router.post(f"{API}/repos/{FORK}/merge-upstream").respond(200, json={})
    router.get(f"{API}/repos/{FORK}/git/commits/{SHA}").respond(200, json={"tree": {"sha": TREE}})
    router.post(f"{API}/repos/{FORK}/git/blobs").respond(201, json={"sha": "d" * 40})
    router.post(f"{API}/repos/{FORK}/git/trees").respond(201, json={"sha": "e" * 40})
    router.post(f"{API}/repos/{FORK}/git/commits").respond(201, json={"sha": NEW_COMMIT})
    router.post(f"{API}/repos/{FORK}/git/refs").respond(ref_status, json={})
    router.post(f"{API}/repos/{UP}/pulls").respond(
        201, json={"number": 12, "html_url": f"https://github.com/{UP}/pull/12"}
    )


def _calls(router: respx.MockRouter) -> list[tuple[str, str]]:
    return [(c.request.method, c.request.url.path) for c in router.calls]


def test_open_draft_pr_call_sequence() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        pr = _host().open_draft_pr(_draft())
        assert pr == OpenedPr(
            number=12, url=f"https://github.com/{UP}/pull/12", head=f"firstline-bot:{BRANCH}"
        )
        assert _calls(router) == [
            ("POST", f"/repos/{FORK}/merge-upstream"),
            ("GET", f"/repos/{FORK}/git/commits/{SHA}"),
            ("POST", f"/repos/{FORK}/git/blobs"),
            ("POST", f"/repos/{FORK}/git/trees"),
            ("POST", f"/repos/{FORK}/git/commits"),
            ("POST", f"/repos/{FORK}/git/refs"),
            ("POST", f"/repos/{UP}/pulls"),
        ]
        by = {c.request.url.path: c.request for c in router.calls}
        merge = json.loads(by[f"/repos/{FORK}/merge-upstream"].content)
        assert merge == {"branch": "main"}
        blob = json.loads(by[f"/repos/{FORK}/git/blobs"].content)
        assert blob["encoding"] == "base64"
        assert base64.b64decode(blob["content"]) == b"a = 1\nb = 3\n"
        tree = json.loads(by[f"/repos/{FORK}/git/trees"].content)
        assert tree["base_tree"] == TREE
        assert tree["tree"] == [
            {"path": "src/app.py", "mode": "100644", "type": "blob", "sha": "d" * 40}
        ]
        commit = json.loads(by[f"/repos/{FORK}/git/commits"].content)
        assert commit["message"] == f"Fix b\n\n{MARKER}"
        assert commit["parents"] == [SHA] and commit["tree"] == "e" * 40
        ref = json.loads(by[f"/repos/{FORK}/git/refs"].content)
        assert ref == {"ref": f"refs/heads/{BRANCH}", "sha": NEW_COMMIT}
        pull = json.loads(by[f"/repos/{UP}/pulls"].content)
        assert pull == {
            "title": "Fix b",
            "body": f"Body\n\n{MARKER}",
            "head": f"firstline-bot:{BRANCH}",
            "base": "main",
            "draft": True,
        }
        # two different tokens: fork token on the fork, PR token on the upstream
        assert (
            by[f"/repos/{FORK}/git/refs"].headers["authorization"] == "Bearer synthetic-fork-token"
        )
        assert by[f"/repos/{UP}/pulls"].headers["authorization"] == "Bearer synthetic-pr-token"


def test_executable_mode_kept() -> None:
    reader = _reader(executable={"run.sh"})
    draft = _draft(
        [FileChange(path="run.sh", action="modify", hunks=[H(1, ["echo hi"], ["echo yo"])])]
    )
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        _host(reader).open_draft_pr(draft)
        tree = json.loads(
            next(c for c in router.calls if c.request.url.path.endswith("/trees")).request.content
        )
        assert tree["tree"][0]["mode"] == "100755"


def test_existing_branch_same_sha_ok_different_sha_error() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router, ref_status=422)
        router.get(f"{API}/repos/{FORK}/git/ref/heads/{BRANCH}").respond(
            200, json={"object": {"sha": NEW_COMMIT}}
        )
        assert _host().open_draft_pr(_draft()).number == 12
    with respx.mock(assert_all_called=False) as router:
        _stub(router, ref_status=422)
        router.get(f"{API}/repos/{FORK}/git/ref/heads/{BRANCH}").respond(
            200, json={"object": {"sha": "9" * 40}}
        )
        with pytest.raises(NotSentError) as err:
            _host().open_draft_pr(_draft())
        assert err.value.retryable is False
        assert not any(c.request.url.path.endswith("/pulls") for c in router.calls)


@pytest.mark.parametrize("status", [409, 422])
def test_merge_upstream_conflict_tolerated(status: int) -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{FORK}/merge-upstream").respond(status, json={})
        assert _host().open_draft_pr(_draft()).number == 12


def test_base_commit_missing_in_mirror_permanent() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        draft = _draft().model_copy(
            update={"change": _draft().change.model_copy(update={"base_commit": "1" * 40})}
        )
        with pytest.raises(NotSentError, match="base commit") as err:
            _host().open_draft_pr(draft)
        assert err.value.retryable is False
        assert router.calls.call_count == 0


@pytest.mark.parametrize(
    ("status", "retryable", "waits"),
    [
        (401, True, True),  # operator-fixable (a token, a permission): wait an hour
        (403, True, True),
        (404, True, True),
        (500, True, False),
        (429, True, False),
        (400, False, False),
        (422, False, False),
    ],
)
def test_failure_before_pr_is_not_sent(status: int, retryable: bool, waits: bool) -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{FORK}/git/trees").respond(status, json={"message": "secret"})
        with pytest.raises(NotSentError) as err:
            _host(clock=lambda: NOW).open_draft_pr(_draft())
        assert err.value.retryable is retryable
        assert err.value.retry_at == (NOW + timedelta(hours=1) if waits else None)
        assert "secret" not in str(err.value)
        assert not any(c.request.url.path.endswith("/pulls") for c in router.calls)


def test_network_error_before_pr_is_retryable_not_sent() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{FORK}/git/blobs").mock(side_effect=httpx.ConnectError("x"))
        with pytest.raises(NotSentError) as err:
            _host().open_draft_pr(_draft())
        assert err.value.retryable is True


def test_failure_after_pr_request_propagates_unchanged() -> None:
    """Maybe sent (a 5xx, a timeout after the request went out): never a NotSentError."""
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{UP}/pulls").respond(502, json={})
        with pytest.raises(RetryableError) as err:
            _host().open_draft_pr(_draft())
        assert not isinstance(err.value, NotSentError)
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{UP}/pulls").mock(side_effect=httpx.ReadTimeout("x"))
        with pytest.raises(RetryableError) as err:
            _host().open_draft_pr(_draft())
        assert not isinstance(err.value, NotSentError)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, {"message": "Bad credentials"}),
        (403, {"message": "Resource not accessible by personal access token"}),
        (404, {"message": "Not Found"}),
        (
            422,
            {
                "message": "Validation Failed",
                "errors": [
                    {"message": "Draft pull requests are not supported in this repository."}
                ],
            },
        ),
        (400, {"message": "Problems parsing JSON"}),
    ],
)
def test_definite_refusal_at_pr_creation_is_not_sent_and_waits(
    status: int, body: dict[str, object]
) -> None:
    """A definite 4xx at the create-PR request: nothing was created and an operator can fix
    it (a token, a permission, drafts turned off), so the built change waits an hour."""
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{UP}/pulls").respond(status, json=body)
        with pytest.raises(NotSentError) as err:
            _host(clock=lambda: NOW).open_draft_pr(_draft())
        assert err.value.retryable is True
        assert err.value.retry_at == NOW + timedelta(hours=1)
        assert str(status) in str(err.value)
        assert "Bad credentials" not in str(err.value)


def test_rate_limited_pr_creation_is_not_sent() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{UP}/pulls").respond(429, headers={"retry-after": "60"})
        with pytest.raises(NotSentError) as err:
            _host(clock=lambda: NOW).open_draft_pr(_draft())
        assert err.value.retryable is True
        assert err.value.retry_at is not None


def test_connect_error_at_pr_creation_is_not_sent() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{UP}/pulls").mock(side_effect=httpx.ConnectError("x"))
        with pytest.raises(NotSentError) as err:
            _host().open_draft_pr(_draft())
        assert err.value.retryable is True


def test_pr_already_exists_at_creation_is_found() -> None:
    from firstline.ports.codehost import PullRequestExistsError

    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{UP}/pulls").respond(
            422,
            json={
                "message": "Validation Failed",
                "errors": [
                    {"message": f"A pull request already exists for firstline-bot:{BRANCH}."}
                ],
            },
        )
        router.get(f"{API}/repos/{UP}/pulls").respond(
            200, json=[{"number": 9, "html_url": f"https://github.com/{UP}/pull/9"}]
        )
        with pytest.raises(PullRequestExistsError) as err:
            _host().open_draft_pr(_draft())
        assert err.value.pr.number == 9


def test_pr_already_exists_but_not_found_waits() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{UP}/pulls").respond(
            422, json={"errors": [{"message": "A pull request already exists for x:y."}]}
        )
        router.get(f"{API}/repos/{UP}/pulls").respond(200, json=[])
        with pytest.raises(NotSentError) as err:
            _host(clock=lambda: NOW).open_draft_pr(_draft())
        assert err.value.retryable is True
        assert err.value.retry_at == NOW + timedelta(hours=1)


def test_base_commit_missing_in_the_fork_uploads_nothing() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.get(f"{API}/repos/{FORK}/git/commits/{SHA}").respond(404, json={})
        with pytest.raises(NotSentError, match="base commit not in the fork") as err:
            _host().open_draft_pr(_draft())
        assert err.value.retryable is False
        assert _calls(router) == [
            ("POST", f"/repos/{FORK}/merge-upstream"),
            ("GET", f"/repos/{FORK}/git/commits/{SHA}"),
        ]


def test_repo_mismatch_not_sent() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        with pytest.raises(NotSentError) as err:
            _host().open_draft_pr(_draft(repo="other"))
        assert err.value.retryable is False and router.calls.call_count == 0


def test_splice_error_not_sent() -> None:
    bad = [FileChange(path="src/app.py", action="modify", hunks=[H(2, ["zzz"], ["q"])])]
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        with pytest.raises(NotSentError) as err:
            _host().open_draft_pr(_draft(bad))
        assert err.value.retryable is False and router.calls.call_count == 0


@pytest.mark.parametrize("path", ["src/app.py", "src", "src/app.py/x.py", "run.sh/y", "SRC/APP.PY"])
def test_create_never_replaces_existing_tree_or_blob(path: str) -> None:
    files = [FileChange(path=path, action="create", hunks=[H(1, [], ["x"])])]
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        with pytest.raises(NotSentError) as err:
            _host().open_draft_pr(_draft(files))
        assert err.value.retryable is False and router.calls.call_count == 0


def test_create_new_file_ok() -> None:
    files = [FileChange(path="src/new/mod.py", action="create", hunks=[H(1, [], ["x = 1"])])]
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        _host().open_draft_pr(_draft(files))
        blob = json.loads(
            next(c for c in router.calls if c.request.url.path.endswith("/blobs")).request.content
        )
        assert base64.b64decode(blob["content"]) == b"x = 1\n"


# -- find_pr -------------------------------------------------------------------------


def _pr(number: int, head: str, body: str, login: str = "firstline-bot") -> dict[str, object]:
    return {
        "number": number,
        "html_url": f"https://github.com/{UP}/pull/{number}",
        "body": body,
        "state": "open",
        "head": {"ref": head, "user": {"login": login}},
    }


def test_find_pr_by_head_branch() -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.get(
            f"{API}/repos/{UP}/pulls", params={"head": f"firstline-bot:{BRANCH}", "state": "all"}
        )
        route.respond(200, json=[_pr(7, BRANCH, "x")])
        found = _host().find_pr(_draft())
        assert found == OpenedPr(
            number=7, url=f"https://github.com/{UP}/pull/7", head=f"firstline-bot:{BRANCH}"
        )


def test_find_pr_by_marker_when_head_lookup_finds_none() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(
            f"{API}/repos/{UP}/pulls", params={"head": f"firstline-bot:{BRANCH}", "state": "all"}
        ).respond(200, json=[])
        router.get(
            f"{API}/repos/{UP}/pulls", params={"state": "open", "per_page": "100", "page": "1"}
        ).respond(
            200,
            json=[
                _pr(3, "other", f"mine {MARKER}", login="someone-else"),
                _pr(8, "renamed-branch", f"text\n{MARKER}"),
            ],
        )
        found = _host().find_pr(_draft())
        assert found is not None and found.number == 8
        assert found.head == "firstline-bot:renamed-branch"


def test_find_pr_none() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(
            f"{API}/repos/{UP}/pulls", params={"head": f"firstline-bot:{BRANCH}", "state": "all"}
        ).respond(200, json=[])
        router.get(
            f"{API}/repos/{UP}/pulls", params={"state": "open", "per_page": "100", "page": "1"}
        ).respond(200, json=[_pr(3, "x", "no marker")])
        assert _host().find_pr(_draft()) is None


# -- doctor --------------------------------------------------------------------------


def _fork_json(parent: str = UP, push: bool = True) -> dict[str, object]:
    return {"fork": True, "parent": {"full_name": parent}, "permissions": {"push": push}}


def test_doctor_ok_public() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/repos/{FORK}").respond(200, json=_fork_json())
        router.get(f"{API}/repos/{UP}").respond(200, json={"private": False})
        out = _host().doctor(UP, FORK)
        assert [s for s, _ in out] == ["ok", "ok", "ok"]


def test_doctor_parent_mismatch_error() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/repos/{FORK}").respond(200, json=_fork_json(parent="x/y"))
        router.get(f"{API}/repos/{UP}").respond(200, json={"private": False})
        out = _host().doctor(UP, FORK)
        assert any(s == "error" and "parent" in m for s, m in out)


def test_doctor_no_push_error() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/repos/{FORK}").respond(200, json=_fork_json(push=False))
        router.get(f"{API}/repos/{UP}").respond(200, json={"private": False})
        assert any(s == "error" and "push" in m for s, m in _host().doctor(UP, FORK))


def _private(router: respx.MockRouter) -> respx.Route:
    router.get(f"{API}/repos/{FORK}").respond(200, json=_fork_json())
    router.get(f"{API}/repos/{UP}").respond(200, json={"private": True})
    return router.get(f"{API}/repos/{UP}/actions/permissions/fork-pr-workflows-private-repos")


def test_doctor_private_secrets_on_error() -> None:
    with respx.mock(assert_all_called=False) as router:
        _private(router).respond(
            200, json={"send_secrets_and_variables": True, "send_write_tokens_to_workflows": False}
        )
        assert any(s == "error" and "secrets" in m for s, m in _host().doctor(UP, FORK))


def test_doctor_private_secrets_off_ok() -> None:
    with respx.mock(assert_all_called=False) as router:
        _private(router).respond(
            200, json={"send_secrets_and_variables": False, "send_write_tokens_to_workflows": False}
        )
        assert all(s == "ok" for s, _ in _host().doctor(UP, FORK))


def test_doctor_unreadable_setting_warns() -> None:
    with respx.mock(assert_all_called=False) as router:
        _private(router).respond(403, json={})
        out = _host().doctor(UP, FORK)
        assert any(s == "warn" for s, _ in out) and not any(s == "error" for s, _ in out)


def test_doctor_private_check_off_skips_setting() -> None:
    with respx.mock(assert_all_called=False) as router:
        route = _private(router).respond(403, json={})
        out = _host().doctor(UP, FORK, private_check=False)
        assert not route.called
        assert not any(s == "warn" for s, _ in out)


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"send_secrets_and_variables": False, "send_write_tokens_to_workflows": True}, "error"),
        ({"send_secrets_and_variables": False}, "warn"),
        ({"send_secrets_and_variables": False, "send_write_tokens_to_workflows": "no"}, "warn"),
        ({"send_secrets_and_variables": "no", "send_write_tokens_to_workflows": False}, "warn"),
    ],
)
def test_doctor_write_tokens_setting(body: dict[str, object], status: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        _private(router).respond(200, json=body)
        out = _host().doctor(UP, FORK)
        assert status in {s for s, _ in out}
        assert "ok" != out[-1][0]


def test_doctor_fork_unreachable_errors() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/repos/{FORK}").respond(404, json={})
        router.get(f"{API}/repos/{UP}").respond(200, json={"private": False})
        assert any(s == "error" for s, _ in _host().doctor(UP, FORK))


# -- real content over redacted lines (R18a) ---------------------------------------------

REAL_APP = "\n".join(
    [
        "def run():",
        "    return 1",
        "",
        'OWNER = "ops@example.com"',
        "def other():",
        "    return 2",
        "",
    ]
)


def test_real_values_on_untouched_lines_in_pr(tmp_path: Path) -> None:
    repo = FakeRepo(
        spec=spec("file:///fake/web-app.git"), files={"src/app.py": REAL_APP}, commit=SHA
    )
    reader = FakeCodeReader([repo], limits=CodeLimits())
    snap = reader.export_snapshot(REPO, tmp_path / "snap")
    assert "ops@example.com" not in (snap.repo_dir / "src/app.py").read_text()
    ws = Workspace.create(
        snap,
        tmp_path / "scratch",
        clean=CleanMap.build(snap, reader),
        rules=PathRules(paths=("**",), allow_manifests=False),
        real_paths=reader.real_paths(REPO, SHA),
        max_files=10,
        max_changed_lines=300,
        originals=frozenset({"ops@example.com"}),
    )
    ws.edit_file("src/app.py", "return 2", "return 20")
    draft = _draft().model_copy(update={"change": ws.change()})
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        _host(reader).open_draft_pr(draft)
        blob = json.loads(
            next(c for c in router.calls if c.request.url.path.endswith("/blobs")).request.content
        )
        text = base64.b64decode(blob["content"]).decode()
        assert text == REAL_APP.replace("return 2", "return 20")
        assert 'OWNER = "ops@example.com"' in text


# -- fix round 1 --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 429, 401, 403, 404, 400])
def test_find_pr_failures_are_not_notsent(status: int) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/repos/{UP}/pulls").respond(status, json={})
        retryable = status != 400
        with pytest.raises(RetryableError if retryable else PermanentError) as err:
            _host(clock=lambda: NOW).find_pr(_draft())
        assert not isinstance(err.value, NotSentError)
        if status in (401, 403, 404):  # operator-fixable: wait an hour
            assert isinstance(err.value, RetryableError)
            assert err.value.retry_at == NOW + timedelta(hours=1)


def test_find_pr_network_error_is_retryable() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/repos/{UP}/pulls").mock(side_effect=httpx.ConnectError("x"))
        with pytest.raises(RetryableError) as err:
            _host().find_pr(_draft())
        assert not isinstance(err.value, NotSentError)


def test_find_pr_keeps_rate_limit_retry_after() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/repos/{UP}/pulls").respond(403, headers={"retry-after": "30"}, json={})
        with pytest.raises(RetryableError) as err:
            _host().find_pr(_draft())
        assert getattr(err.value, "retry_after", None) == 30.0


@pytest.mark.parametrize(
    ("action", "path"),
    [
        ("create", ".github/workflows/x.yml"),
        ("modify", ".github/workflows/ci.yml"),
        ("create", "package.json"),
        ("modify", "run.sh/../src/app.py"),
        ("create", ".env"),
        ("create", "docs/readme.md"),  # outside paths=("src/**",)
        ("create", "src/./x.py"),
        ("create", "src/app.py"),  # exists at the base commit
    ],
)
def test_path_policy_reapplied_with_zero_calls(action: str, path: str) -> None:
    hunk = H(1, [], ["x"]) if action == "create" else H(1, ["a"], ["b"])
    files = [FileChange(path=path, action=action, hunks=[hunk])]  # type: ignore[arg-type]
    reader = _reader({"src/app.py": "a\n", ".github/workflows/ci.yml": "a\n"})
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        with pytest.raises(NotSentError) as err:
            _host(reader, paths=("src/**",)).open_draft_pr(_draft(files))
        assert err.value.retryable is False
        assert router.calls.call_count == 0
        if action == "create":
            assert path not in str(err.value)
            assert "<new file #1>" in str(err.value)


def test_manifest_allowed_when_repo_allows_it() -> None:
    reader = _reader({"package.json": "a\n"})
    files = [FileChange(path="package.json", action="modify", hunks=[H(1, ["a"], ["b"])])]
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        _host(reader, allow_manifests=True).open_draft_pr(_draft(files))


def test_unknown_repo_and_empty_change_not_sent() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        host = GitHubCodeHost.from_config(_cfg(), _reader(), fix_repos={})
        with pytest.raises(NotSentError):
            host.open_draft_pr(_draft())
        with pytest.raises(NotSentError, match="empty change"):
            _host().open_draft_pr(
                _draft().model_copy(update={"change": Change(repo=REPO, base_commit=SHA, files=[])})
            )
        assert router.calls.call_count == 0


def test_unexpected_prep_error_becomes_not_sent() -> None:
    class Boom:
        def real_paths(self, repo: str, commit: str) -> frozenset[str]:
            raise OSError("disk")

        def real_file(self, *a: object, **k: object) -> None:
            raise OSError("disk")

    host = GitHubCodeHost.from_config(_cfg(), Boom(), fix_repos={REPO: _spec()})  # type: ignore[arg-type]
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        with pytest.raises(NotSentError, match="OSError") as err:
            host.open_draft_pr(_draft())
        assert err.value.retryable is False and router.calls.call_count == 0


def test_unencodable_text_becomes_not_sent() -> None:
    files = [
        FileChange(path="src/app.py", action="modify", hunks=[H(2, ["b = 2"], ["b = \ud800"])])
    ]
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        with pytest.raises(NotSentError, match="UnicodeEncodeError"):
            _host().open_draft_pr(_draft(files))
        assert router.calls.call_count == 0


def test_lone_surrogate_title_not_sent() -> None:
    draft = _draft().model_copy(update={"title": "Fix \ud800"})
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        with pytest.raises(NotSentError, match="UnicodeEncodeError") as err:
            _host().open_draft_pr(draft)
        assert err.value.retryable is False
        assert not any(c.request.url.path.endswith("/pulls") for c in router.calls)


def test_decoding_error_before_pr_not_sent() -> None:
    with respx.mock(assert_all_called=False) as router:
        _stub(router)
        router.post(f"{API}/repos/{FORK}/git/trees").mock(side_effect=httpx.DecodingError("x"))
        with pytest.raises(NotSentError, match="DecodingError"):
            _host().open_draft_pr(_draft())
        assert not any(c.request.url.path.endswith("/pulls") for c in router.calls)


def test_file_change_without_hunks_refused_with_zero_calls() -> None:
    for action, path in (("modify", "src/app.py"), ("create", "src/new.py")):
        files = [FileChange(path=path, action=action, hunks=[])]  # type: ignore[arg-type]
        with respx.mock(assert_all_called=False) as router:
            _stub(router)
            with pytest.raises(NotSentError, match="no changes") as err:
                _host().open_draft_pr(_draft(files))
            assert err.value.retryable is False and router.calls.call_count == 0
            if action == "create":
                assert path not in str(err.value)
