"""The rules every fix-lane spec and edit must pass.

`validate_spec` checks a drafted spec before it can wait for approval. `check_change` applies
to the whole change before a PR: only lines whose redacted text equals the real text may
change, and added text carries no placeholder, no redaction original, no PII and no secret.
Reasons never echo the offending text, only its kind or location.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from firstline.connectors.code.paths import glob_match, is_denied, normalize_path
from firstline.ports.agent import FixSpec
from firstline.ports.code import PathNotAllowedError
from firstline.ports.codehost import Change, FileChange, Hunk
from firstline.safety.quote_guard import quote_overlap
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
# A spec's prose is checked for copied ticket text at the assist-note shingle (12 words).
TICKET_QUOTE_WORDS = 12
# Unicode categories a changed path may never contain: control (Cc), format (Cf: bidi
# overrides, zero-width characters), line and paragraph separators (Zl, Zp).
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _matches_any(patterns: Sequence[str], path: str) -> bool:
    folded = path.casefold()
    return any(glob_match(p.casefold(), folded) for p in patterns)


@dataclass(frozen=True)
class PathRules:
    paths: tuple[str, ...]
    allow_manifests: bool

    def refusal(self, path: str) -> str | None:
        if any(unicodedata.category(ch) in _UNSAFE_CATEGORIES for ch in path):
            # Bidi overrides, zero-width and other format characters make a path read as
            # another one in a diff or a review.
            return "path has a control, format or line separator character"
        if unicodedata.normalize("NFC", path) != path:
            return "path is not in Unicode normal form (NFC)"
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


def _shown(path: str, number: int, originals: frozenset[str]) -> str:
    """How a reason names a planned path: the path itself only when it is a clean repo path
    whose text passes the added-text rules, else its position (it may hold what it is
    refused for)."""
    try:
        clean = normalize_path(path) == path
    except PathNotAllowedError:
        clean = False
    return path if clean and text_refusal(path, originals) is None else f"<change #{number}>"


def _spec_texts(spec: FixSpec) -> list[tuple[str, str]]:
    """Every prose field of the spec, labelled as a reason names it."""
    texts = [("title", spec.title), ("problem", spec.problem)]
    texts += [(f"change #{n} what", c.what) for n, c in enumerate(spec.change, start=1)]
    for label, items in (
        ("tests", spec.tests),
        ("risks", spec.risks),
        ("out_of_scope", spec.out_of_scope),
    ):
        texts += [(label, text) for text in items]
    return texts


def _scrub_categories(
    leaves: Sequence[str], originals: frozenset[str], allowed_hosts: frozenset[str]
) -> list[str]:
    """Scrub violation categories over each leaf and over all of them joined (a value split
    across fields); a link is named without its host."""
    found: list[str] = []
    for text in [*leaves, "\n".join(leaves)]:
        for v in scrub(text, originals=originals, allowed_hosts=allowed_hosts).violations:
            category = "link" if v.startswith("link:") else v
            if category not in found:
                found.append(category)
    return found


def validate_spec(
    spec: FixSpec,
    *,
    snapshot_files: frozenset[str],
    real_paths: frozenset[str],
    rules: PathRules,
    max_files: int,
    ticket_texts: Sequence[str],
    originals: frozenset[str],
    allowed_hosts: frozenset[str],
) -> list[str]:
    """Every check a drafted spec must pass before it waits for approval; the reasons, empty
    when it passes.

    Paths: each passes the repo's path rules (`rules`, the fixed deny lists included), is
    listed once (casefolded), and a `modify` names a file in the snapshot (`snapshot_files`,
    what the agent could read) while a `create` names nothing in the real tree (`real_paths`:
    no file, no directory and no file as a parent, casefolded) and holds no placeholder,
    original or PII.
    At most `max_files` changes. No prose field copies ticket text (`quote_overlap` against
    `ticket_texts`, the redacted ticket the agent was shown), and nothing fails the scrub.
    """
    reasons: list[str] = []
    if len(spec.change) > max_files:
        reasons.append(f"spec changes {len(spec.change)} files; the limit is {max_files}")
    real_folded = frozenset(p.casefold() for p in real_paths)
    real_dirs = frozenset(d for p in real_folded for d in _prefixes(p))
    seen: set[str] = set()
    for number, planned in enumerate(spec.change, start=1):
        path = planned.path
        shown = _shown(path, number, originals)
        why = rules.refusal(path)
        if why:
            reasons.append(f"{shown}: {why}")
            continue
        folded = path.casefold()  # one file on a case-insensitive checkout
        if folded in seen:
            reasons.append(f"{shown}: listed more than once")
            continue
        seen.add(folded)
        if planned.action == "modify":
            if path not in snapshot_files:
                reasons.append(f"{shown}: not a file in the snapshot")
            continue
        why = text_refusal(path, originals)
        if why:
            reasons.append(f"{shown}: path {why}")
        elif folded in real_folded:
            reasons.append(f"{shown}: file already exists in the repo")
        elif folded in real_dirs:
            reasons.append(f"{shown}: path is a directory in the repo")
        elif any(p in real_folded for p in _prefixes(folded)):
            reasons.append(f"{shown}: a parent of this path is a file in the repo")

    texts = _spec_texts(spec)
    sources = list(ticket_texts)
    for label in dict.fromkeys(
        label for label, text in texts if quote_overlap(text, sources, n=TICKET_QUOTE_WORDS)
    ):
        reasons.append(f"{label} copies ticket text verbatim")
    leaves = [text for _, text in texts] + [c.path for c in spec.change]
    categories = _scrub_categories(leaves, originals, allowed_hosts)
    if categories:
        reasons.append(f"spec text fails the scrub: {', '.join(categories)}")
    return reasons


def slug(key: str) -> str:
    """Lowercase `[a-z0-9-]`, at most 40 characters ('ticket' when nothing is left)."""
    s = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:40].strip("-")
    return s or "ticket"


def branch_name(key: str, run_id: str) -> str:
    return f"firstline/{slug(key)}-{run_id[:8]}"
