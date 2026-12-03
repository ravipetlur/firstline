"""GitHub code host for the fix lane: a draft PR from the bot's fork, via the Git Data API.

Only `firstline.actions.writeback` may call `open_draft_pr`. The change (line hunks, checked
against the redacted snapshot) is spliced into the *real* files at the snapshot commit, so
untouched lines keep their real bytes, and the new commit's parent is that snapshot commit.

REST endpoints used (GitHub REST API, version 2022-11-28):

- `POST /repos/{fork}/merge-upstream` `{"branch"}`: sync the fork's base branch (200; 409 on
  a merge conflict and 422 for any other reason are tolerated: the fork only needs the
  snapshot commit, which shares the upstream object store).
- `GET /repos/{fork}/git/commits/{sha}`: the base commit's tree, before any upload (404 or
  422: the commit is not in the fork, which is permanent).
- `POST /repos/{fork}/git/blobs` `{"content", "encoding": "base64"}`.
- `POST /repos/{fork}/git/trees` `{"base_tree", "tree": [{path, mode, type, sha}]}`.
- `POST /repos/{fork}/git/commits` `{"message", "tree", "parents"}`.
- `POST /repos/{fork}/git/refs` `{"ref": "refs/heads/<branch>", "sha"}`; an existing ref
  (422) is read with `GET /repos/{fork}/git/ref/heads/{branch}`.
- `POST /repos/{upstream}/pulls` `{"title", "body", "head": "<fork owner>:<branch>",
  "base", "draft": true}` (with the PR token).
- `GET /repos/{upstream}/pulls?head=<owner>:<branch>&state=all`, then
  `GET /repos/{upstream}/pulls?state=open&per_page=100&page=N`: `find_pr`.
- doctor: `GET /repos/{fork}` (`permissions.push`, `fork`, `parent.full_name`),
  `GET /repos/{upstream}` (`private`), and for a private upstream
  `GET /repos/{upstream}/actions/permissions/fork-pr-workflows-private-repos`
  (`send_secrets_and_variables` or `send_write_tokens_to_workflows` true is an error;
  a missing or non-boolean value is a warning).

Errors, one taxonomy for every request:
- not sent, an operator can fix it, so wait OPERATOR_RETRY (an hour): 401, 403 and 404 on any
  request, and any definite 4xx (or 3xx) answer to the create-PR request but "already exists"
  (a 422 when drafts are turned off, say). `open_draft_pr` raises
  `NotSentError(retryable=True, retry_at=...)`; `find_pr` `RetryableError(retry_at=...)`.
- not sent, passing: 429 and throttling, 5xx and network errors before the create-PR request,
  and a connection that never reached the host for it: `NotSentError(retryable=True)`
  (carrying the rate limit's reset time when GitHub gave one).
- "a pull request already exists" (422) at creation: `find_pr`, then
  `PullRequestExistsError` with what it found.
- maybe sent: a 5xx or a timeout or broken connection after the create-PR request went out
  propagates as `RetryableError` (Writeback records it `uncertain` and asks `find_pr` later).
- not sent, permanent: a hunk that does not splice, the path policy, a base commit missing
  from the mirror or the fork, the wrong repo, any other 4xx before the create-PR request:
  `NotSentError(retryable=False)`; `find_pr` `PermanentError`.
Before any call, `open_draft_pr` re-applies the fix path policy (`engine.fix_rules.PathRules`
with the repo's `FixRepoSpec`) to every file.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal, cast

import httpx

from firstline.clock import utcnow
from firstline.config import FixGitHubConfig
from firstline.connectors.base import PermanentError, RetryableError
from firstline.connectors.code.catalog import FixRepoSpec
from firstline.connectors.github.issues import (
    API_VERSION,
    BearerAuth,
    GitHubRateLimitedError,
    rate_limit_hook,
)
from firstline.connectors.http import RateLimitedError, read_only_client, write_client
from firstline.engine.fix_rules import PathRules
from firstline.ports.code import (
    PathNotAllowedError,
    QueryTimeoutError,
    RealCodeReader,
    RepoUnavailableError,
)
from firstline.ports.codehost import (
    FileChange,
    Hunk,
    NotSentError,
    OpenedPr,
    PullRequestDraft,
    PullRequestExistsError,
)

_BOM = b"\xef\xbb\xbf"
_MAX_SEARCH_PAGES = 5
# 401, 403, 404: a token, a permission or a repo an operator must fix; nothing was sent.
OPERATOR_FIXABLE = frozenset({401, 403, 404})
OPERATOR_RETRY = timedelta(hours=1)
Status = Literal["ok", "warn", "error"]


class SpliceError(ValueError):
    """A hunk does not match the real file."""


# -- splice ----------------------------------------------------------------------------


def _physical_lines(real: bytes) -> list[list[bytes]]:
    """`[content, terminator]` per line; content keeps any CR before the LF."""
    out: list[list[bytes]] = []
    for raw in real.split(b"\n"):
        out.append([raw, b"\n"])
    if out and out[-1][0] == b"":
        out.pop()  # the file ended with LF
    elif out:
        out[-1][1] = b""  # the last line has no terminator
    return out


def _text(content: bytes) -> str:
    return content.decode("utf-8", errors="replace").rstrip("\r")


def splice(real: bytes, hunks: Sequence[Hunk]) -> bytes:
    """Apply `hunks` to the real bytes.

    Lines are numbered as `CleanMap` numbers them (UTF-8 with replacement, BOM off line 1,
    LF split, trailing CRs off). Each hunk's `old` must equal those lines. Untouched lines
    are written back as their original bytes; added lines take the file's ending (CRLF when
    the first line ends so); the final-newline state and a BOM are kept.
    """
    bom = real.startswith(_BOM)
    real = real.removeprefix(_BOM)
    lines = _physical_lines(real)
    if not real:
        eol, final_nl = b"\n", True
    else:
        first_ends_crlf = bool(lines) and lines[0][0].endswith(b"\r") and lines[0][1] == b"\n"
        eol = b"\r\n" if first_ends_crlf else b"\n"
        final_nl = real.endswith(b"\n")
    texts = [_text(c) for c, _ in lines]
    ordered = sorted(hunks, key=lambda h: h.start)
    prev_end = 1
    for h in ordered:
        end = h.start + len(h.old)
        if h.start < prev_end or end - 1 > len(lines) or h.start - 1 > len(lines):
            raise SpliceError("a hunk overlaps another or lies outside the file")
        old = texts[h.start - 1 : end - 1]
        if old != h.old:
            raise SpliceError("a hunk's old lines differ from the file")
        if any("\ufffd" in line for line in old):
            raise SpliceError("a hunk replaces a line that is not valid UTF-8")
        if bom and h.start == 1 and h.old:
            raise SpliceError("a hunk replaces line 1 of a file with a BOM")
        prev_end = end
    for h in reversed(ordered):
        added = [[ln.encode("utf-8"), eol] for ln in h.new]
        lines[h.start - 1 : h.start - 1 + len(h.old)] = added
    for item in lines[:-1]:
        if not item[1]:
            item[1] = eol
    if lines and not final_nl:
        lines[-1][1] = b""
    elif lines and not lines[-1][1]:
        lines[-1][1] = eol
    body = b"".join(c + t for c, t in lines)
    return _BOM + body if bom else body


# -- host --------------------------------------------------------------------------------


def _labels(files: Sequence[FileChange]) -> list[str]:
    """Names for messages: a modified path as is, a created one as `<new file #N>`."""
    out: list[str] = []
    created = 0
    for f in files:
        if f.action == "create":
            created += 1
            out.append(f"<new file #{created}>")
        else:
            out.append(f.path)
    return out


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return max(0.0, float(resp.headers["Retry-After"]))
    except (KeyError, ValueError):
        return None


def _obj(value: Any) -> dict[str, Any]:
    """A JSON object from a response, or {} for anything else."""
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _objs(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [_obj(v) for v in cast("list[Any]", value)]


def _sha(value: Any) -> str:
    sha = _obj(value).get("sha")
    if not isinstance(sha, str) or not sha:
        raise NotSentError("github returned no sha", retryable=False)
    return sha


class GitHubCodeHost:
    def __init__(
        self,
        cfg: FixGitHubConfig,
        real: RealCodeReader,
        *,
        read_client: httpx.Client,
        write_client: httpx.Client,
        pr_client: httpx.Client,
        fix_repos: Mapping[str, FixRepoSpec],
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._cfg = cfg
        self._fix_repos = fix_repos
        self._real = real
        self._read = read_client
        self._write = write_client
        self._pr = pr_client
        self._clock = clock

    @classmethod
    def from_config(
        cls,
        cfg: FixGitHubConfig,
        real: RealCodeReader,
        *,
        fix_repos: Mapping[str, FixRepoSpec],
        clock: Callable[[], datetime] = utcnow,
    ) -> GitHubCodeHost:
        base = str(cfg.api_url).rstrip("/")
        fork_auth = BearerAuth(cfg.fork_token.resolve("fix.github fork token"))
        pr_auth = BearerAuth(cfg.pr_token_ref().resolve("fix.github pr token"))
        read = read_only_client(base, pr_auth, allowed_post_paths=frozenset())
        write = write_client(base, fork_auth)
        pr = write_client(base, pr_auth)
        for client in (read, write, pr):
            client.headers.update(
                {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION}
            )
            # Statuses are classified here (a tolerated 409 must not raise); only
            # GitHub's throttling is turned into an exception by the hook.
            client.event_hooks = {
                "request": client.event_hooks.get("request", []),
                "response": [rate_limit_hook(clock)],
            }
        return cls(
            cfg,
            real,
            read_client=read,
            write_client=write,
            pr_client=pr,
            fix_repos=fix_repos,
            clock=clock,
        )

    # -- requests ------------------------------------------------------------------

    def _send(
        self,
        client: httpx.Client,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, str] | None = None,
        tolerate: frozenset[int] = frozenset(),
    ) -> httpx.Response:
        """One request; failures are `RetryableError` (429, 5xx, network; 401, 403 and 404
        with `retry_at` OPERATOR_RETRY on) or `PermanentError` (any other 4xx)."""
        label = f"{method} {path}"
        try:
            resp = client.request(method, path, json=json, params=params)
        except httpx.TransportError:
            raise RetryableError(f"github {label}: network error") from None
        code = resp.status_code
        if code < 300 or code in tolerate:
            try:
                resp.json()
            except ValueError:
                raise PermanentError(f"github {label}: unreadable response") from None
            return resp
        if code == 429:
            raise RateLimitedError(f"github {label}: status 429", _retry_after(resp))
        if code >= 500:
            raise RetryableError(f"github {label}: status {code}")
        if code in OPERATOR_FIXABLE:
            raise RetryableError(
                f"github {label}: status {code}", retry_at=self._clock() + OPERATOR_RETRY
            )
        raise PermanentError(f"github {label}: status {code}")

    def _limit_retry(self, exc: RetryableError) -> datetime | None:
        """When a throttled or refused request is worth trying again, if it said."""
        if exc.retry_at is not None:
            return exc.retry_at
        if isinstance(exc, GitHubRateLimitedError) and exc.reset_at is not None:
            return exc.reset_at
        if isinstance(exc, RateLimitedError) and exc.retry_after is not None:
            return self._clock() + timedelta(seconds=exc.retry_after)
        return None

    def _call(self, client: httpx.Client, method: str, path: str, **kw: Any) -> httpx.Response:
        """A request made before the PR is sent: any failure is a `NotSentError`."""
        try:
            return self._send(client, method, path, **kw)
        except RetryableError as exc:
            raise NotSentError(str(exc), retryable=True, retry_at=self._limit_retry(exc)) from None
        except PermanentError as exc:
            raise NotSentError(str(exc), retryable=False) from None

    # -- find_pr ---------------------------------------------------------------------

    def find_pr(self, draft: PullRequestDraft) -> OpenedPr | None:
        owner = draft.fork.split("/")[0]
        head = f"{owner}:{draft.branch}"
        up = f"/repos/{draft.upstream}/pulls"
        found = _objs(
            self._send(self._read, "GET", up, params={"head": head, "state": "all"}).json()
        )
        if found:
            return _opened(found[0], head)
        for page in range(1, _MAX_SEARCH_PAGES + 1):
            items = _objs(
                self._send(
                    self._read,
                    "GET",
                    up,
                    params={"state": "open", "per_page": "100", "page": str(page)},
                ).json()
            )
            for pr in items:
                pr_head = _obj(pr.get("head"))
                if _obj(pr_head.get("user")).get("login") != owner:
                    continue
                if draft.marker in str(pr.get("body") or ""):
                    ref = pr_head.get("ref") or draft.branch
                    return _opened(pr, f"{owner}:{ref}")
            if len(items) < 100:
                break
        return None

    # -- open_draft_pr ---------------------------------------------------------------

    def _prepare(self, draft: PullRequestDraft) -> list[tuple[str, bytes, str]]:
        """(path, real-spliced bytes, mode) per file; no network."""
        try:
            return self._prepare_files(draft)
        except NotSentError:
            raise
        except RepoUnavailableError:
            raise NotSentError("base commit not in mirror", retryable=False) from None
        except QueryTimeoutError:
            raise NotSentError("code mirror timed out", retryable=True) from None
        except PathNotAllowedError:
            raise NotSentError("a changed path is not allowed", retryable=False) from None
        except Exception as exc:
            raise NotSentError(type(exc).__name__, retryable=False) from None

    def _prepare_files(self, draft: PullRequestDraft) -> list[tuple[str, bytes, str]]:
        change = draft.change
        if change.repo != draft.repo:
            raise NotSentError("change is for another repo", retryable=False)
        if not change.files:
            raise NotSentError("empty change", retryable=False)
        fix = self._fix_repos.get(change.repo)
        if fix is None:
            raise NotSentError("repo has no fix settings", retryable=False)
        rules = PathRules(paths=tuple(fix.paths), allow_manifests=fix.allow_manifests)
        labels = _labels(change.files)
        for f, label in zip(change.files, labels, strict=True):
            if not f.hunks:
                raise NotSentError(f"{label}: no changes", retryable=False)
            why = rules.refusal(f.path)
            if why:
                raise NotSentError(f"{label}: {why}", retryable=False)
        paths = self._real.real_paths(change.repo, change.base_commit)
        return [
            self._file(change.repo, change.base_commit, f, paths, label)
            for f, label in zip(change.files, labels, strict=True)
        ]

    def _file(
        self, repo: str, commit: str, f: FileChange, paths: frozenset[str], label: str
    ) -> tuple[str, bytes, str]:
        if f.action == "create":
            folded = f.path.casefold()
            parts = folded.split("/")
            parents = {"/".join(parts[:i]) for i in range(1, len(parts))}
            existing = {p.casefold() for p in paths}
            if (
                folded in existing
                or any(p.startswith(folded + "/") for p in existing)
                or parents & existing
            ):
                raise NotSentError(f"{label}: path exists in the repo", retryable=False)
            return f.path, self._splice(b"", f.hunks, label), "100644"
        real = self._real.real_file(repo, commit, f.path)
        if real is None:
            raise NotSentError(f"{label}: not a file at the base commit", retryable=False)
        mode = "100755" if real.executable else "100644"
        return f.path, self._splice(real.data, f.hunks, label), mode

    @staticmethod
    def _splice(real: bytes, hunks: Sequence[Hunk], path: str) -> bytes:
        try:
            return splice(real, hunks)
        except SpliceError:
            raise NotSentError(
                f"{path}: change does not match the real file", retryable=False
            ) from None

    def open_draft_pr(self, draft: PullRequestDraft) -> OpenedPr:
        files = self._prepare(draft)
        try:
            self._push(draft, files)
        except NotSentError:
            raise
        except Exception as exc:
            raise NotSentError(type(exc).__name__, retryable=False) from None
        return self._open_pr(draft)

    def _push(self, draft: PullRequestDraft, files: list[tuple[str, bytes, str]]) -> None:
        """Everything before the create-PR request: the fork gets the branch."""
        fork, base = draft.fork, draft.change.base_commit
        self._call(
            self._write,
            "POST",
            f"/repos/{fork}/merge-upstream",
            json={"branch": draft.base_branch},
            tolerate=frozenset({409, 422}),
        )
        # The base commit, before any upload: a fork without it can never take the change.
        found = self._call(
            self._write, "GET", f"/repos/{fork}/git/commits/{base}", tolerate=frozenset({404, 422})
        )
        if found.status_code >= 300:
            raise NotSentError("base commit not in the fork", retryable=False)
        parent = _obj(found.json())
        entries: list[dict[str, str]] = []
        for path, data, mode in files:
            blob = self._call(
                self._write,
                "POST",
                f"/repos/{fork}/git/blobs",
                json={"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"},
            ).json()
            entries.append({"path": path, "mode": mode, "type": "blob", "sha": _sha(blob)})
        tree = self._call(
            self._write,
            "POST",
            f"/repos/{fork}/git/trees",
            json={"base_tree": _sha(parent.get("tree")), "tree": entries},
        ).json()
        commit = self._call(
            self._write,
            "POST",
            f"/repos/{fork}/git/commits",
            json={
                "message": f"{draft.title}\n\n{draft.marker}",
                "tree": _sha(tree),
                "parents": [base],
            },
        ).json()
        self._ensure_ref(fork, draft.branch, _sha(commit))

    def _open_pr(self, draft: PullRequestDraft) -> OpenedPr:
        head = f"{draft.fork.split('/')[0]}:{draft.branch}"
        label = "github create pull request"
        try:
            resp = self._pr.request(
                "POST",
                f"/repos/{draft.upstream}/pulls",
                json={
                    "title": draft.title,
                    "body": draft.body,
                    "head": head,
                    "base": draft.base_branch,
                    "draft": True,
                },
            )
        except RateLimitedError as exc:  # GitHub answered: throttled, nothing created
            raise NotSentError(
                f"{label}: rate limited", retryable=True, retry_at=self._limit_retry(exc)
            ) from None
        except RetryableError as exc:
            if isinstance(exc.__cause__, httpx.ConnectError | httpx.ConnectTimeout):
                # The connection never reached the host: the request was not sent.
                raise NotSentError(f"{label}: network error", retryable=True) from None
            raise  # it may have gone out (a timeout or a broken connection): uncertain
        code = resp.status_code
        if code >= 500:
            raise RetryableError(f"{label}: status {code}")  # it may have been created
        if code == 429:
            raise NotSentError(
                f"{label}: status 429",
                retryable=True,
                retry_at=self._limit_retry(RateLimitedError(label, _retry_after(resp))),
            )
        if code == 422 and "already exists" in resp.text.casefold():
            try:
                existing = self.find_pr(draft)
            except (RetryableError, PermanentError):
                existing = None  # refused all the same: nothing was created by this request
            if existing is not None:
                raise PullRequestExistsError(existing)
        if code >= 300:
            # A definite refusal: nothing was created, and an operator can fix it (a token, a
            # permission, drafts turned off): wait, never fail the built change.
            raise NotSentError(
                f"{label}: status {code}",
                retryable=True,
                retry_at=self._clock() + OPERATOR_RETRY,
            )
        return _opened(_obj(resp.json()), head)

    def _ensure_ref(self, fork: str, branch: str, sha: str) -> None:
        resp = self._call(
            self._write,
            "POST",
            f"/repos/{fork}/git/refs",
            json={"ref": f"refs/heads/{branch}", "sha": sha},
            tolerate=frozenset({422}),
        )
        if resp.status_code < 300:
            return
        existing = _obj(
            self._call(self._write, "GET", f"/repos/{fork}/git/ref/heads/{branch}").json()
        )
        if _obj(existing.get("object")).get("sha") != sha:
            raise NotSentError("the branch exists at a different commit", retryable=False)

    # -- doctor ------------------------------------------------------------------------

    def doctor(
        self, upstream: str, fork: str, private_check: bool = True
    ) -> list[tuple[Status, str]]:
        out: list[tuple[Status, str]] = []
        try:
            info = _obj(self._call(self._write, "GET", f"/repos/{fork}").json())
        except NotSentError as exc:
            out.append(("error", f"fork token cannot read the fork ({exc})"))
        else:
            if _obj(info.get("permissions")).get("push") is True:
                out.append(("ok", "fork token can push to the fork"))
            else:
                out.append(("error", "fork token cannot push to the fork"))
            parent = _obj(info.get("parent")).get("full_name")
            if info.get("fork") is True and parent == upstream:
                out.append(("ok", f"fork parent is {upstream}"))
            else:
                out.append(("error", f"fork parent is not {upstream}"))
        private = False
        try:
            up = _obj(self._call(self._pr, "GET", f"/repos/{upstream}").json())
        except NotSentError as exc:
            out.append(("error", f"PR token cannot read the upstream ({exc})"))
        else:
            out.append(("ok", "PR token can read the upstream"))
            private = up.get("private") is True
        if private and private_check:
            out.append(self._secrets_setting(upstream))
        return out

    def _secrets_setting(self, upstream: str) -> tuple[Status, str]:
        path = f"/repos/{upstream}/actions/permissions/fork-pr-workflows-private-repos"
        try:
            data = _obj(self._call(self._pr, "GET", path).json())
        except NotSentError:
            return "warn", "cannot read the fork-PR secrets setting; check it by hand"
        secrets = data.get("send_secrets_and_variables")
        tokens = data.get("send_write_tokens_to_workflows")
        if secrets is True:
            return "error", "fork pull requests receive secrets and variables"
        if tokens is True:
            return "error", "fork pull requests receive write tokens"
        if not isinstance(secrets, bool) or not isinstance(tokens, bool):
            return "warn", "the fork-PR secrets setting is incomplete; check it by hand"
        return "ok", "fork pull requests receive no secrets and no write tokens"


def _opened(pr: Any, head: str) -> OpenedPr:
    return OpenedPr(number=int(pr["number"]), url=str(pr["html_url"]), head=head)
