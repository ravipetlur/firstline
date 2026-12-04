"""Pure path rules for the code reader: normalisation, globs, deny-list, include/exclude."""

from __future__ import annotations

import re
from collections.abc import Sequence
from fnmatch import fnmatchcase

from firstline.ports.code import InvalidRequestError, PathNotAllowedError

# Lowercase fnmatch patterns, applied to every casefolded path segment. A bare
# `credentials` is deliberately absent: it would hide ordinary source directories.
DENY_SEGMENTS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "*.gpg",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    "*id_rsa*",
    "*id_dsa*",
    "*id_ecdsa*",
    "*id_ed25519*",
    "secrets",
    ".secrets",
    "*credentials*.json",
    "*service-account*.json",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    ".htpasswd",
    ".dockercfg",
    ".docker",
    ".aws",
    ".ssh",
    ".gnupg",
    "*.env",
    "*.tfvars.json",
    ".kube",
    "kubeconfig*",
    ".pgpass",
    ".boto",
    "*.ppk",
    "*.dockerconfigjson",
    ".terraform",
    ".git",
)

_MAX_PATH = 1024
_MAX_GLOB = 256
# C0 and C1 controls and the two Unicode line breaks: never part of a path or a shown name.
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def normalize_path(path: str) -> str:
    """Return a clean repo-relative path or raise `PathNotAllowedError`."""
    if not path or len(path) > _MAX_PATH:
        raise PathNotAllowedError("path is empty or too long")
    if "\\" in path or CONTROL_RE.search(path):
        raise PathNotAllowedError("path contains forbidden characters")
    if path.startswith("/") or _DRIVE_RE.match(path):
        raise PathNotAllowedError("absolute paths are not allowed")
    segments = [s for s in path.split("/") if s not in ("", ".")]
    if ".." in segments:
        raise PathNotAllowedError("'..' segments are not allowed")
    if not segments:
        raise PathNotAllowedError("path is empty")
    return "/".join(segments)


def validate_glob(glob: str) -> str:
    """Return the glob with separators normalised, or raise `InvalidRequestError`.

    Strips one leading `/`, then a leading `./`, repeated `/` and one trailing `/`.
    """
    if len(glob) > _MAX_GLOB:
        raise InvalidRequestError("glob is too long")
    if "\\" in glob or CONTROL_RE.search(glob):
        raise InvalidRequestError("glob contains forbidden characters")
    if glob.startswith("/"):
        glob = glob[1:]
    segments = [s for s in glob.split("/") if s not in ("", ".")]
    if ".." in segments:
        raise InvalidRequestError("'..' segments are not allowed in a glob")
    if not segments:
        raise InvalidRequestError("glob is empty")
    return "/".join(segments)


def glob_match(glob: str, path: str) -> bool:
    """Match an already validated glob against a normalised path.

    A glob without `/` matches the basename. Otherwise it matches segment by segment:
    `**` consumes zero or more whole segments (dynamic programming), every other
    segment goes through `fnmatchcase`.
    """
    if "/" not in glob:
        return fnmatchcase(path.rsplit("/", 1)[-1], glob)
    pats = glob.split("/")
    segs = path.split("/")
    n, m = len(pats), len(segs)
    # ok[j]: pats[i:] matches segs[j:], built from i = n down to 0.
    ok = [False] * m + [True]
    for i in range(n - 1, -1, -1):
        pat = pats[i]
        nxt = [False] * (m + 1)
        if pat == "**":
            seen = False
            for j in range(m, -1, -1):
                seen = seen or ok[j]
                nxt[j] = seen
        else:
            for j in range(m):
                nxt[j] = ok[j + 1] and fnmatchcase(segs[j], pat)
        ok = nxt
    return ok[0]


def is_denied(path: str) -> bool:
    """True when any segment matches the deny-list (case-insensitive).

    `path` must already be normalised by `normalize_path`.
    """
    return any(
        fnmatchcase(segment.casefold(), pattern)
        for segment in path.split("/")
        for pattern in DENY_SEGMENTS
    )


def is_included(path: str, include: Sequence[str], exclude: Sequence[str]) -> bool:
    """Matches some include glob and no exclude glob.

    `path` must already be normalised by `normalize_path`.
    """
    return any(glob_match(g, path) for g in include) and not any(
        glob_match(g, path) for g in exclude
    )
