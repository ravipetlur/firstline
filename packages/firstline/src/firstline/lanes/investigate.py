"""Investigate lane, pure logic: repo selection, evidence checks, note and proposals.

No agent calls and no I/O beyond reading snapshot files to check line ranges. The engine job
(which owns the agent run, the ledger and the redactor) calls these functions.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from firstline.actions.models import ActionProposal, Note, NoteSection, SlackMessage
from firstline.autonomy import ActionKind
from firstline.case import Case
from firstline.config import InvestigateConfig
from firstline.lanes.triage import TriageVerdict
from firstline.ports.agent import Evidence, Finding
from firstline.ports.code import RepoMatch
from firstline.safety.quote_guard import quote_overlap

__all__ = [
    "CheckedFinding",
    "RepoEntry",
    "RepoMatch",
    "code_ref_repo",
    "proposals",
    "render_note",
    "select_repos",
    "validate_finding",
]

STAGE = "investigate"
# Code is terse, so a shorter shingle than the assist-note default (12 words) is already a copy.
CODE_QUOTE_WORDS = 8
UNVERIFIED_LINE = "Evidence could not be verified against the code, logs or recent changes."
WITHHELD_CAUSE = "Withheld: the stated cause copied source text verbatim. See the evidence refs."
SLACK_MAX_CHARS = 300

# repo:path:Lstart-Lend, or repo:path:Ln for one line. "L10-24" is also accepted.
_CODE_REF = re.compile(r"(?P<repo>[^:\s]+):(?P<path>.+):L(?P<a>\d{1,9})(?:-L?(?P<b>\d{1,9}))?")
# kb, ticket and log refs are echoed into the note, so each kind has a strict id format.
# KB ids are paths relative to the KB root (tools/kb.py), so up to three lowercase dir segments
# are allowed; dots are only allowed in a trailing ".md".
_REF_FORMATS: dict[str, re.Pattern[str]] = {
    "ticket": re.compile(
        r"[A-Z][A-Z0-9]{0,19}-\d{1,9}|[A-Za-z0-9-]{1,39}/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}#\d{1,9}"
    ),
    "kb": re.compile(r"(?:[a-z0-9][a-z0-9_-]{0,40}/){0,3}[a-z0-9][a-z0-9_-]{0,80}(?:\.md)?"),
    # query name, optionally "@<n>h" or "@<n>d" for the window
    "log": re.compile(r"[a-z0-9][a-z0-9_-]{0,63}(?:@\d{1,3}[hd])?"),
}
_REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
REASON_MAX = 80


def _clip(text: str) -> str:
    text = _CONTROL.sub("?", text)
    return text if len(text) <= REASON_MAX else text[: REASON_MAX - 3] + "..."


_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepoEntry(_Model):
    """What repo selection needs from one catalog repo (spec answer 8).

    The code catalog (`repos.yaml`, read by the code reader) is the only source; the app turns
    each catalog entry into one of these. URLs and include/exclude globs stay with the reader.
    """

    name: str  # becomes a directory name in the snapshot: no separators, no "..", no leading dot
    description: str = ""
    default_branch: str = "main"
    match: RepoMatch = RepoMatch()

    @field_validator("name")
    @classmethod
    def _safe_name(cls, v: str) -> str:
        if not _REPO_NAME.fullmatch(v) or ".." in v:
            raise ValueError("repo name must match [A-Za-z0-9][A-Za-z0-9._-]{0,99} with no '..'")
        return v


class CheckedFinding(Finding):
    """A `Finding` after output checks: evidence may be empty when every item was dropped."""

    evidence: list[Evidence] = Field(default_factory=lambda: list[Evidence](), max_length=8)


# -- repo selection --------------------------------------------------------------------


def _components(case: Case) -> set[str]:
    out: set[str] = set()
    for key, value in case.fields.items():
        if key.lower() in ("component", "components"):
            out.update(p.strip().lower() for p in re.split(r"[,;]", value) if p.strip())
    return out


def select_repos(
    entries: list[RepoEntry], case: Case, verdict: TriageVerdict, max_repos: int
) -> list[RepoEntry]:
    """Top `max_repos` repos by number of matched signals; ties by catalog order.

    `case` must be the redacted case. A repo with no matching signal is never selected.
    """
    text = f"{case.title}\n{case.body}".lower()
    comps = _components(case)
    labels = {lb.lower() for lb in verdict.labels}
    scored: list[tuple[int, int, RepoEntry]] = []
    for idx, entry in enumerate(entries):
        m = entry.match
        score = int(verdict.route in m.routes)
        score += sum(1 for lb in set(m.labels) if lb.lower() in labels)
        score += sum(1 for c in set(m.components) if c.lower() in comps)
        score += sum(1 for k in set(m.keywords) if k.strip() and k.lower() in text)
        if score > 0:
            scored.append((score, idx, entry))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [e for _, _, e in scored[: max(max_repos, 0)]]


# -- output checks ---------------------------------------------------------------------


def _lines(text: str) -> list[str]:
    """Lines numbered as the exporter (`split_lines`) and the CLI's Read number them: split on
    "\n" only (not on form feeds, lone carriage returns or Unicode separators), a trailing
    newline ends the last line, and a "\r" before the "\n" is dropped. The file is decoded
    from bytes, so no newline translation happens first."""
    if not text:
        return []
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def _check_code(ref: str, snapshots: Mapping[str, Path]) -> tuple[str | None, str | None]:
    """Return (cited_text, None) when valid, else (None, reason). Never raises."""
    shown = _clip(ref)
    m = None if _CONTROL.search(ref) else _CODE_REF.fullmatch(ref.strip())
    if m is None:
        return None, f"code ref {shown!r} is not repo:path:Lstart-Lend"
    repo, rel = m["repo"], m["path"]
    root = snapshots.get(repo)
    if root is None:
        return None, f"repo {_clip(repo)!r} is not part of this run"
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        return None, f"path {_clip(rel)!r} escapes the snapshot"
    start = int(m["a"])
    end = int(m["b"]) if m["b"] is not None else start
    if start < 1 or end < start:
        return None, f"line range in {shown!r} is zero or reversed"
    try:
        root_real = root.resolve()
        target = (root / rel_path).resolve()
        if not target.is_relative_to(root_real):
            return None, f"path {_clip(rel)!r} escapes the snapshot"
        if not target.is_file():
            return None, f"file {_clip(rel)!r} is not in the {_clip(repo)!r} snapshot"
        lines = _lines(target.read_bytes().decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return None, f"file for {shown!r} could not be read"
    if end > len(lines):
        return None, f"line range in {shown!r} is past the end of the file ({len(lines)} lines)"
    return "\n".join(lines[start - 1 : end]), None


def code_ref_repo(ref: str) -> str | None:
    """The repo a `repo:path:Lstart-Lend` code ref points into; None when the ref is malformed
    (parsed exactly as `validate_finding` parses it)."""
    m = None if _CONTROL.search(ref) else _CODE_REF.fullmatch(ref.strip())
    return None if m is None else m["repo"]


def _is_safe_ref(kind: str, ref: str) -> bool:
    return _REF_FORMATS[kind].fullmatch(ref) is not None


def _sha_known(ref: str, shas: set[str]) -> bool:
    ref = ref.strip()
    return ref in shas or (len(ref) >= 7 and any(s.startswith(ref) for s in shas))


def _query_called(ref: str, called: set[str]) -> bool:
    ref = ref.strip()
    return ref in called or ref.split("@", 1)[0] in called


def validate_finding(
    finding: Finding,
    snapshots: Mapping[str, Path],
    called_queries: set[str],
    shas: set[str],
) -> tuple[CheckedFinding, list[str]]:
    """Drop evidence that cannot be verified; return the cleaned finding and drop reasons.

    If nothing survives, confidence is forced to `low` and `evidence` is empty (hence the
    `CheckedFinding` type; `render_note(..., verified=False)` then says so). The quote guard
    runs over `likely_cause` and each `detail`, against the cited snapshot lines.
    """
    dropped: list[str] = []
    kept: list[Evidence] = []
    cited: list[str] = []
    for ev in finding.evidence:
        source: list[str] = []
        if ev.kind == "code":
            text, reason = _check_code(ev.ref, snapshots)
            if reason is not None or text is None:
                dropped.append(reason or f"code ref {ev.ref!r} is invalid")
                continue
            source = [text]
            cited.append(text)  # the cause is checked against every valid cited range
        elif ev.kind in ("kb", "ticket", "log") and not _is_safe_ref(ev.kind, ev.ref):
            dropped.append(f"unsafe ref {_clip(ev.ref)!r}")
            continue
        elif ev.kind == "change" and not _sha_known(ev.ref, shas):
            dropped.append(f"commit {_clip(ev.ref)!r} was not returned by recent_changes")
            continue
        elif ev.kind == "log" and not _query_called(ev.ref, called_queries):
            dropped.append(f"log query {_clip(ev.ref)!r} was not called in this run")
            continue
        if source and quote_overlap(ev.detail, source, n=CODE_QUOTE_WORDS):
            dropped.append(f"detail for {_clip(ev.ref)!r} copied source text verbatim")
            continue
        kept.append(ev)

    confidence = finding.confidence
    cause = finding.likely_cause
    if cited and quote_overlap(cause, cited, n=CODE_QUOTE_WORDS):
        dropped.append("likely_cause copied source text verbatim")
        cause = WITHHELD_CAUSE
        confidence = "low"
    if not kept:
        confidence = "low"
    cleaned = CheckedFinding(
        **finding.model_dump(exclude={"evidence", "likely_cause", "confidence"}),
        likely_cause=cause,
        confidence=confidence,
        evidence=kept,
    )
    return cleaned, dropped


# -- note and proposals ----------------------------------------------------------------


def render_note(finding: Finding, run_id: str, verified: bool) -> Note:
    cause = [f"Confidence: {finding.confidence}", finding.likely_cause]
    evidence = [f"[{e.kind}] {e.ref}: {e.detail}" for e in finding.evidence]
    if not verified:
        evidence.insert(0, UNVERIFIED_LINE)
    return Note(
        run_id=run_id,
        title=f"Firstline investigation: {finding.summary}",
        sections=[
            NoteSection(heading="Likely cause", lines=cause),
            NoteSection(heading="Evidence", lines=evidence),
            NoteSection(heading="What to check", lines=[f"- {s}" for s in finding.what_to_check]),
        ],
    )


def _slack_text(finding: Finding, key: str) -> str:
    summary = _URL.sub("", finding.summary)
    summary = re.sub(r"[@<>]", "", summary)
    summary = " ".join(summary.split())
    text = (
        f"[{key}] Firstline investigated a bug report and thinks it needs engineering "
        f"(confidence {finding.confidence}). {summary}"
    )
    return text[:SLACK_MAX_CHARS]


def proposals(
    finding: Finding, run_id: str, cfg: InvestigateConfig, *, key: str
) -> list[ActionProposal]:
    """One investigation note, plus Slack when engineering is needed and confidence >= medium.

    The Slack text starts with the ticket key, as triage's does (`[KEY] ...`). source/key/
    revision on the proposals are left empty: the worker overwrites them with the job's values
    (as it does for assist proposals).
    """
    verified = bool(finding.evidence)
    out = [
        ActionProposal(
            kind=ActionKind.INVESTIGATION_NOTE,
            run_id=run_id,
            source="",
            key="",
            revision="",
            stage=STAGE,
            note=render_note(finding, run_id, verified),
        )
    ]
    if (
        cfg.slack_when == "needs_engineering"
        and finding.needs_engineering
        and finding.confidence in ("medium", "high")
    ):
        out.append(
            ActionProposal(
                kind=ActionKind.SLACK_MESSAGE,
                run_id=run_id,
                source="",
                key="",
                revision="",
                stage=STAGE,
                slack=SlackMessage(text=_slack_text(finding, key)),
            )
        )
    return out
