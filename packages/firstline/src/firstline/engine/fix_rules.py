"""The rules every fix-lane edit must pass, applied to the whole change before a PR.

Only lines whose redacted text equals the real text may change, and added text carries no
placeholder, no redaction original, no PII and no secret. Reasons never echo the offending
text, only its kind or location.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from firstline.connectors.code.paths import glob_match, is_denied, normalize_path
from firstline.ports.code import PathNotAllowedError
from firstline.ports.codehost import Change, FileChange, Hunk
from firstline.safety.redact import find_matches
from firstline.safety.scrub import scrub

FIXED_DENY: tuple[str, ...] = (
    ".github/**",
    ".gitlab-ci.yml",
    ".circleci/**",
    ".buildkite/**",
    "Jenkinsfile",
    "azure-pipelines.yml",
    ".travis.yml",
    ".gitmodules",
    ".gitattributes",
    "CODEOWNERS",
    "**/CODEOWNERS",
)

MANIFESTS: tuple[str, ...] = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements*.txt",
    "*.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "Gemfile",
    "pom.xml",
    "build.gradle*",
)

PLACEHOLDER = re.compile(r"<[A-Z]+_[0-9a-f]{6}>")
_REDACTED_MARKER = "<REDACTED_"


def _matches_any(patterns: Sequence[str], path: str) -> bool:
    folded = path.casefold()
    return any(glob_match(p.casefold(), folded) for p in patterns)


@dataclass(frozen=True)
class PathRules:
    paths: tuple[str, ...]
    allow_manifests: bool

    def refusal(self, path: str) -> str | None:
        try:
            clean = normalize_path(path)
        except PathNotAllowedError:
            return "path is not a clean repo-relative path"
        if clean != path:
            return "path is not a clean repo-relative path"
        if is_denied(path):
            return "path is on the secret deny list"
        if _matches_any(FIXED_DENY, path):
            return "path is CI, automation or ownership metadata"
        if not self.allow_manifests and _matches_any(MANIFESTS, path):
            return "path is a dependency manifest or lockfile"
        if not any(glob_match(g, path) for g in self.paths):
            return "path is outside the paths this repo allows"
        return None


def text_refusal(text: str, originals: frozenset[str]) -> str | None:
    """Why added text may not be written, or None when it is clean."""
    if PLACEHOLDER.search(text):
        return "contains a redaction placeholder"
    if _REDACTED_MARKER in text:
        return "contains a redaction marker"
    folded = text.casefold()
    if any(o and o.casefold() in folded for o in originals):
        return "contains a redacted original value"
    found = find_matches(text)
    if found:
        return f"contains {found[0][2].lower()}-like data"
    result = scrub(text, originals=originals, allowed_hosts=frozenset())
    for violation in result.violations:
        if violation.startswith("leak:"):
            return "contains a redacted original value"
        if violation.startswith("pii:"):
            return f"contains {violation[4:].lower()}-like data"
    return None


def hunks(base: Sequence[str], new: Sequence[str]) -> list[Hunk]:
    """Hunks (no context) that turn `base` into `new`."""
    matcher = difflib.SequenceMatcher(None, base, new, autojunk=False)
    return [
        Hunk(start=i1 + 1, old=list(base[i1:i2]), new=list(new[j1:j2]))
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
        if tag != "equal"
    ]


def _prefixes(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _check_file(
    f: FileChange,
    *,
    protected: Callable[[str, int], bool],
    rules: PathRules,
    real_folded: frozenset[str],
    real_dirs: frozenset[str],
    originals: frozenset[str],
) -> list[str]:
    reasons: list[str] = []
    why = rules.refusal(f.path)
    if why:
        reasons.append(f"{f.path}: {why}")
        return reasons
    if not f.hunks:
        return [f"{f.path}: no changes"]
    if f.action == "create":
        folded = f.path.casefold()
        if folded in real_folded:
            reasons.append(f"{f.path}: file already exists in the repo")
        elif folded in real_dirs:
            reasons.append(f"{f.path}: path is a directory in the repo")
        elif any(p in real_folded for p in _prefixes(folded)):
            reasons.append(f"{f.path}: a parent of this path is a file in the repo")
        if len(f.hunks) != 1 or f.hunks[0].start != 1 or f.hunks[0].old:
            reasons.append(f"{f.path}: a new file must be one insert at line 1")
    else:
        end = 0
        for h in sorted(f.hunks, key=lambda h: h.start):
            if h.start < end:
                reasons.append(f"{f.path}: overlapping hunks at line {h.start}")
            end = h.start + len(h.old)
        bad = sorted(
            {
                h.start + i
                for h in f.hunks
                for i in range(len(h.old))
                if protected(f.path, h.start + i)
            }
        )
        if bad:
            lines = ", ".join(str(n) for n in bad)
            reasons.append(f"{f.path}: lines {lines} are protected and may not change")
    added = "\n".join(line for h in f.hunks for line in h.new)
    why = text_refusal(added, originals)
    if why:
        reasons.append(f"{f.path}: added text {why}")
    return reasons


def check_change(
    change: Change,
    *,
    protected: Callable[[str, int], bool],
    rules: PathRules,
    real_paths: frozenset[str],
    max_files: int,
    max_changed_lines: int,
    originals: frozenset[str],
) -> list[str]:
    """Every rule on the whole change; the reasons, empty when the change is clean."""
    reasons: list[str] = []
    if len(change.files) > max_files:
        reasons.append(f"change touches {len(change.files)} files; the limit is {max_files}")
    lines = change.changed_lines()
    if lines > max_changed_lines:
        reasons.append(f"change touches {lines} lines; the limit is {max_changed_lines}")
    real_folded = frozenset(p.casefold() for p in real_paths)
    real_dirs = frozenset(d for p in real_folded for d in _prefixes(p))
    seen: set[str] = set()
    for number, f in enumerate(change.files, start=1):
        if f.action == "create":
            # A refused new path is never echoed: it may hold the text it was refused for.
            why = text_refusal(f.path, originals)
            if why:
                reasons.append(f"<new file #{number}>: path {why}")
                continue
        if f.path in seen:
            reasons.append(f"{f.path}: listed more than once")
            continue
        seen.add(f.path)
        reasons.extend(
            _check_file(
                f,
                protected=protected,
                rules=rules,
                real_folded=real_folded,
                real_dirs=real_dirs,
                originals=originals,
            )
        )
    return reasons


def slug(key: str) -> str:
    """Lowercase `[a-z0-9-]`, at most 40 characters ('ticket' when nothing is left)."""
    s = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:40].strip("-")
    return s or "ticket"


def branch_name(key: str, run_id: str) -> str:
    return f"firstline/{slug(key)}-{run_id[:8]}"
