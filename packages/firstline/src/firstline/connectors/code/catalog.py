"""The repo catalog (`repos.yaml`): the only source of repo names and clone URLs."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated
from urllib.parse import SplitResult, urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from firstline.config import GITHUB_REPO_RE, ConfigError
from firstline.connectors.code.paths import validate_glob
from firstline.ports.code import InvalidRequestError, RepoInfo, RepoMatch, UnknownRepoError

REPOS_FILE = "repos.yaml"

_MAX_LISTED_NAMES = 20
_BAD_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f\u2028\u2029]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_SCP_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9.-]+:[A-Za-z0-9._~/][A-Za-z0-9._~/-]*$"
)
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")
_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


def _valid_port(parts: SplitResult) -> bool:
    try:
        return parts.port is None or parts.port > 0
    except ValueError:
        return False


def validate_remote_url(url: str) -> str:
    """Accept only https, ssh, scp-style and file remotes; raise ValueError otherwise."""
    if not url or url.startswith("-") or _BAD_CHARS_RE.search(url):
        raise ValueError("invalid repo url")
    if _SCP_RE.match(url):
        return url
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ValueError("invalid repo url") from exc
    if "?" in url or "#" in url or parts.query or parts.fragment:
        raise ValueError("repo url must not have a query or fragment")
    scheme = parts.scheme
    if url[: len(scheme)] != scheme:
        raise ValueError("repo url scheme must be lowercase")
    if scheme == "file":
        if parts.netloc or not parts.path.startswith("/") or not parts.path.strip("/"):
            raise ValueError("file url must be file:///absolute/path")
        return url
    if scheme not in ("https", "ssh"):
        raise ValueError("repo url must be https, ssh, scp-style or file")
    if parts.netloc.endswith(":"):
        raise ValueError("empty port in repo url")
    # IPv6 literals are unsupported: _HOST_RE rejects them.
    host = parts.hostname
    if not host or not _HOST_RE.match(host) or not parts.path.strip("/"):
        raise ValueError("repo url needs a host and a path")
    if not _valid_port(parts) or parts.password is not None:
        raise ValueError("invalid repo url")
    if scheme == "https":
        if parts.username is not None:
            raise ValueError("https repo url must not contain credentials")
    elif parts.username is not None and not _USER_RE.match(parts.username):
        raise ValueError("invalid ssh user")
    return url


def url_host(url: str) -> str | None:
    """Lowercase host of an https URL (for credential matching), else None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname:
        return None
    return parts.hostname.lower()


def _check_branch(value: str) -> str:
    if ".." in value or "//" in value or "@{" in value or value.endswith(("/", ".", ".lock")):
        raise ValueError("invalid branch name")
    return value


def _check_glob(value: str) -> str:
    try:
        return validate_glob(value)
    except InvalidRequestError as exc:
        raise ValueError(str(exc)) from exc


def _check_name(value: str) -> str:
    if value.endswith(".git"):
        raise ValueError("repo name must not end with .git")
    return value


_Glob = Annotated[str, AfterValidator(_check_glob)]


def _check_github_repo(value: str) -> str:
    if not GITHUB_REPO_RE.fullmatch(value):
        raise ValueError("must look like owner/name")
    return value


def _check_image(value: str) -> str:
    if not value or value.startswith("-") or re.search(r"\s", value):
        raise ValueError("invalid image reference")
    return value


def _check_test_command(value: tuple[str, ...]) -> tuple[str, ...]:
    if not value:
        raise ValueError("test_command must not be empty")
    if any(not item or "\x00" in item for item in value):
        raise ValueError("test_command items must be non-empty and free of NUL")
    return value


class FixRepoSpec(BaseModel):
    """Per-repo settings for the fix lane (`fix:` block of a repos.yaml entry)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    github: Annotated[str, AfterValidator(_check_github_repo)]
    fork: Annotated[str, AfterValidator(_check_github_repo)]
    image: Annotated[str, AfterValidator(_check_image)]
    test_command: Annotated[tuple[str, ...], AfterValidator(_check_test_command)]
    paths: tuple[_Glob, ...] = ("**",)
    allow_manifests: bool = False
    daily_pr_cap: int = Field(default=3, ge=1, le=50)

    @model_validator(mode="after")
    def _distinct(self) -> FixRepoSpec:
        if self.github.casefold() == self.fork.casefold():
            raise ValueError("fork must differ from github")
        return self


class RepoSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: Annotated[str, StringConstraints(pattern=_NAME_RE.pattern), AfterValidator(_check_name)]
    url: Annotated[str, AfterValidator(validate_remote_url)]
    default_branch: Annotated[
        str, StringConstraints(pattern=_BRANCH_RE.pattern), AfterValidator(_check_branch)
    ] = "main"
    description: str = ""
    include: tuple[_Glob, ...] = ("**",)
    exclude: tuple[_Glob, ...] = ()
    # Read by the investigate lane to pick repos; not part of RepoInfo.
    match: RepoMatch = RepoMatch()
    fix: FixRepoSpec | None = None

    @field_validator("description")
    @classmethod
    def _description(cls, value: str) -> str:
        if len(value) > 200 or _CONTROL_RE.search(value):
            raise ValueError("description must be one line of at most 200 characters")
        return value

    def info(self) -> RepoInfo:
        return RepoInfo(
            name=self.name, description=self.description, default_branch=self.default_branch
        )


class RepoCatalog(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    repos: tuple[RepoSpec, ...] = ()

    @model_validator(mode="after")
    def _unique(self) -> RepoCatalog:
        seen: set[str] = set()
        for repo in self.repos:
            if repo.name in seen:
                raise ValueError(f"duplicate repo name {repo.name!r}")
            seen.add(repo.name)
        return self

    def names(self) -> list[str]:
        return [r.name for r in self.repos]

    def get(self, name: str) -> RepoSpec:
        for repo in self.repos:
            if repo.name == name:
                return repo
        known = ", ".join(self.names()[:_MAX_LISTED_NAMES])
        raise UnknownRepoError(f"unknown repo {name!r}; known: {known}")

    @classmethod
    def load(cls, path: Path) -> RepoCatalog:
        try:
            raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read repo catalog {path}: {exc}") from exc
        except yaml.YAMLError as exc:
            raise ConfigError(f"invalid YAML in repo catalog {path}: {exc}") from exc
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConfigError(f"repo catalog {path} must be a mapping")
        try:
            return cls.model_validate(raw)
        except ValidationError as exc:
            detail = "; ".join(
                f"{path}.{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}"
                for e in exc.errors()
            )
            raise ConfigError(f"invalid repo catalog: {detail}") from exc
