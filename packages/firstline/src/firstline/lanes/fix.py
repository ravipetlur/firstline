"""Fix lane, pure logic: the candidate rules, what the agents are shown, the Slack message and
the draft PR body.

No I/O and no connectors (the writeback-boundary import contract). The engine jobs own the
agent runs, the ledger and every check that reads code (`engine/fix_rules.py`).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from firstline.actions.models import SlackMessage
from firstline.lanes.investigate import CheckedFinding, code_ref_repo
from firstline.ports.agent import BuildReport, FixSpec
from firstline.ports.tests import TestRun

__all__ = [
    "WORD_JOINER",
    "fix_candidate",
    "neutralize_mentions",
    "pr_body",
    "render_evidence",
    "render_finding",
    "render_spec",
    "spec_ready_message",
]

NO_CODE_EVIDENCE = "No code evidence."
# Invisible, zero width: breaks GitHub's mention and issue-reference autolinking without
# changing how the text reads.
WORD_JOINER = "\u2060"
# An `@` that starts a GitHub handle or `@org/team`: not preceded by what an email address's
# local part may hold, so `a@example.com` is left alone.
_MENTION = re.compile(r"(?<![\w.+\-])@(?=[A-Za-z0-9])")
# `#N`, `owner#N` and `owner/repo#N` (each would add an event to that issue's timeline, and a
# closing keyword before one would link the PR to it); never twice.
_ISSUE_REF = re.compile(r"(?<!\u2060)#(?=\d)")


def fix_candidate(
    finding: CheckedFinding,
    *,
    fix_repos: frozenset[str],
    labels: Sequence[str],
    skip_labels: Sequence[str],
) -> str | None:
    """The repo to fix when the finding is well scoped, else None.

    Well scoped: confidence high, engineering needed, at least one `code` evidence ref and every
    one of them in the same repo, which has a `fix:` block (`fix_repos`); and the ticket carries
    none of `skip_labels` (compared casefolded). Other evidence kinds do not count either way.
    """
    if finding.confidence != "high" or not finding.needs_engineering:
        return None
    skip = {s.strip().casefold() for s in skip_labels if s.strip()}
    if any(label.strip().casefold() in skip for label in labels):
        return None
    repos: set[str | None] = {code_ref_repo(e.ref) for e in finding.evidence if e.kind == "code"}
    if len(repos) != 1:
        return None
    (repo,) = repos
    return repo if repo is not None and repo in fix_repos else None


def _items(lines: Sequence[str]) -> list[str]:
    return [f"- {line}" for line in lines] or ["- none"]


def render_finding(finding: CheckedFinding) -> str:
    """The checked finding as the spec agent is shown it."""
    out = [
        f"Summary: {finding.summary}",
        f"Confidence: {finding.confidence}",
        f"Needs engineering: {'yes' if finding.needs_engineering else 'no'}",
        f"Affected area: {finding.affected_area or 'unknown'}",
        f"Likely cause: {finding.likely_cause}",
        "Evidence:",
        *_items([f"[{e.kind}] {e.ref}: {e.detail}" for e in finding.evidence]),
        "What to check:",
        *_items(finding.what_to_check),
    ]
    return "\n".join(out)


def render_spec(spec: FixSpec) -> str:
    """The spec as an approver reads it and the build agent is given it."""
    out = [
        f"Title: {spec.title}",
        f"Problem: {spec.problem}",
        "Change:",
        *_items([f"{c.action} {c.path}: {c.what}" for c in spec.change]),
        "Tests:",
        *_items(spec.tests),
        "Risks:",
        *_items(spec.risks),
        "Out of scope:",
        *_items(spec.out_of_scope),
    ]
    return "\n".join(out)


def render_evidence(finding: CheckedFinding, repo: str) -> str:
    """The refs of the finding's `code` evidence in `repo`, and nothing else: no `detail` (the
    investigate agent wrote it after reading the ticket, and it is never checked against the
    ticket), no other kind and no other repo. This is what the build agent sees of the
    investigation."""
    lines = [
        f"- {e.ref}" for e in finding.evidence if e.kind == "code" and code_ref_repo(e.ref) == repo
    ]
    return "\n".join(lines) if lines else NO_CODE_EVIDENCE


def neutralize_mentions(text: str) -> str:
    """`text` with every GitHub mention (`@user`, `@org/team`) and issue reference (`#N`,
    `owner/repo#N`) broken by a word joiner, so public PR text notifies nobody and adds no
    timeline events. Email addresses are left as they are; applying it twice changes nothing.
    For every model-written line of a PR (body, title, commit message)."""
    return _ISSUE_REF.sub(WORD_JOINER + "#", _MENTION.sub("@" + WORD_JOINER, text))


def spec_ready_message(key: str, repo: str) -> SlackMessage:
    return SlackMessage(text=f"Fix spec ready for review: {key} in {repo}")


def _outcome(run: TestRun) -> str:
    if run.timed_out:
        return "timed out"
    return "passed" if run.passed else "failed"


def pr_body(
    spec: FixSpec,
    report: BuildReport,
    runs: Sequence[TestRun],
    approver: str,
    key: str,
    marker: str,
) -> str:
    """The draft PR's body, in the spec's order: the spec's problem and change list, the build
    summary, the test run outcomes (never their output), who approved, the ticket key (never
    ticket text) and, last, the run marker. Model-written text has its GitHub mentions and
    issue references neutralized."""
    runs_lines = [
        f"- Run {n}: {_outcome(r)} ({r.duration_s:.1f} s)" for n, r in enumerate(runs, start=1)
    ]
    out = [
        "## Problem",
        neutralize_mentions(spec.problem),
        "",
        "## Change",
        *_items([neutralize_mentions(f"{c.action} {c.path}: {c.what}") for c in spec.change]),
        "",
        "## Build",
        neutralize_mentions(report.summary),
        "",
        "## Test runs",
        *(runs_lines or ["No test runs."]),
        "",
        f"Opened by Firstline from an approved spec; approved by {approver}",
        f"Ticket: {key}",
        "",
        marker,
    ]
    return "\n".join(out)
