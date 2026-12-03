"""Fix lane, pure logic: candidate rules, renderings, the Slack message and the PR body."""

from __future__ import annotations

import re
from typing import Any

from firstline.lanes.fix import (
    WORD_JOINER,
    fix_candidate,
    neutralize_mentions,
    pr_body,
    render_evidence,
    render_finding,
    render_spec,
    spec_ready_message,
)
from firstline.lanes.investigate import CheckedFinding
from firstline.ports.agent import BuildReport, Evidence, FixSpec, PlannedChange
from firstline.ports.tests import TestRun

REPO = "acme-api"
FIX_REPOS = frozenset({REPO, "billing"})
SKIP = ["firstline-no-fix"]
SENTINEL = "zebra-sentinel-7781"


def code(ref: str = f"{REPO}:webhooks/retry.py:L10-L12", detail: str = "Counter reset") -> Evidence:
    return Evidence(kind="code", ref=ref, detail=detail)


def finding(**over: Any) -> CheckedFinding:
    data: dict[str, Any] = {
        "summary": "Retry loop gives up after one attempt",
        "likely_cause": "The backoff counter is reset on every pass.",
        "confidence": "high",
        "evidence": [code(), code(f"{REPO}:webhooks/backoff.py:L3")],
        "what_to_check": ["Where the retry counter is declared"],
        "affected_area": "webhooks",
        "needs_engineering": True,
    }
    data.update(over)
    return CheckedFinding.model_validate(data)


def candidate(f: CheckedFinding, labels: list[str] | None = None) -> str | None:
    return fix_candidate(f, fix_repos=FIX_REPOS, labels=labels or [], skip_labels=SKIP)


def spec(**over: Any) -> FixSpec:
    data: dict[str, Any] = {
        "title": "Keep the retry counter across passes",
        "problem": "The retry counter is reset inside the loop, so only one attempt runs.",
        "change": [
            PlannedChange(
                path="webhooks/retry.py", action="modify", what="Move the counter out of the loop"
            ),
            PlannedChange(path="tests/test_retry.py", action="create", what="Cover three attempts"),
        ],
        "tests": ["tests/test_retry.py passes"],
        "risks": ["Longer delivery times"],
        "out_of_scope": ["Backoff tuning"],
    }
    data.update(over)
    return FixSpec.model_validate(data)


# -- fix_candidate -------------------------------------------------------------------------


def test_candidate_high_needs_engineering_one_fix_repo() -> None:
    assert candidate(finding()) == REPO


def test_candidate_medium_confidence_is_not() -> None:
    assert candidate(finding(confidence="medium")) is None
    assert candidate(finding(confidence="low")) is None


def test_candidate_must_need_engineering() -> None:
    assert candidate(finding(needs_engineering=False)) is None


def test_candidate_evidence_in_two_repos_is_not() -> None:
    f = finding(evidence=[code(), code("billing:src/invoice.py:L1-L4")])
    assert candidate(f) is None


def test_candidate_without_code_evidence_is_not() -> None:
    assert candidate(finding(evidence=[])) is None
    only_logs = finding(evidence=[Evidence(kind="log", ref="api-errors@24h", detail="timeouts")])
    assert candidate(only_logs) is None


def test_candidate_repo_without_fix_block_is_not() -> None:
    f = finding(evidence=[code("docs-site:pages/index.md:L1")])
    assert candidate(f) is None


def test_candidate_skip_label_is_not() -> None:
    assert candidate(finding(), labels=["bug", "firstline-no-fix"]) is None
    assert candidate(finding(), labels=["Firstline-No-Fix "]) is None  # labels match casefolded
    assert candidate(finding(), labels=["bug", "webhooks"]) == REPO


def test_candidate_ignores_other_evidence_kinds() -> None:
    f = finding(
        evidence=[
            code(),
            Evidence(kind="log", ref="api-errors", detail="timeouts"),
            Evidence(kind="ticket", ref="SUP-9", detail="same symptom"),
            Evidence(kind="change", ref="0123456", detail="tuned backoff"),
        ]
    )
    assert candidate(f) == REPO


def test_candidate_malformed_code_ref_is_not() -> None:
    assert candidate(finding(evidence=[code(), code("not a code ref")])) is None


# -- renderings ----------------------------------------------------------------------------


def test_render_evidence_is_code_evidence_for_the_repo_only() -> None:
    f = finding(
        evidence=[
            code(detail="Counter reset"),
            code("billing:src/invoice.py:L1-L4", detail="Unrelated rounding"),
            Evidence(kind="ticket", ref="SUP-9", detail=f"Customer wrote {SENTINEL}"),
            Evidence(kind="log", ref="api-errors", detail=f"log line {SENTINEL}"),
            Evidence(kind="kb", ref="runbooks/webhooks.md", detail=f"kb {SENTINEL}"),
        ]
    )
    text = render_evidence(f, REPO)
    # Refs only: the investigate agent's own words (it read the ticket) never reach the build.
    assert text == f"- {REPO}:webhooks/retry.py:L10-L12"
    assert "Counter reset" not in text
    assert "billing" not in text and "Unrelated rounding" not in text
    assert SENTINEL not in text
    assert "SUP-9" not in text and "api-errors" not in text and "runbooks" not in text


def test_render_evidence_without_code_evidence_says_so() -> None:
    text = render_evidence(finding(evidence=[]), REPO)
    assert text == "No code evidence."


def test_render_finding_carries_every_part() -> None:
    f = finding(
        evidence=[code(), Evidence(kind="log", ref="api-errors@24h", detail="Timeouts spike")]
    )
    text = render_finding(f)
    for part in (
        "Retry loop gives up after one attempt",
        "The backoff counter is reset on every pass.",
        "high",
        "webhooks",
        f"[code] {REPO}:webhooks/retry.py:L10-L12: Counter reset",
        "[log] api-errors@24h: Timeouts spike",
        "Where the retry counter is declared",
    ):
        assert part in text, part


def test_render_spec_lists_every_section_in_order() -> None:
    text = render_spec(spec())
    parts = [
        "Keep the retry counter across passes",
        "The retry counter is reset inside the loop",
        "modify webhooks/retry.py: Move the counter out of the loop",
        "create tests/test_retry.py: Cover three attempts",
        "tests/test_retry.py passes",
        "Longer delivery times",
        "Backoff tuning",
    ]
    positions = [text.index(p) for p in parts]
    assert positions == sorted(positions)


def test_spec_ready_message() -> None:
    msg = spec_ready_message("SUP-1", REPO)
    assert msg.text == "Fix spec ready for review: SUP-1 in acme-api"
    assert msg.link is None


# -- pr_body -------------------------------------------------------------------------------


def _report(**over: Any) -> BuildReport:
    data: dict[str, Any] = {"summary": "Moved the counter out of the loop and added a test."}
    data.update(over)
    return BuildReport.model_validate(data)


# A GitHub mention or issue reference that would notify someone or add a timeline event.
_PINGS = re.compile(r"(?<![\w.+-])@[A-Za-z0-9]|[\w.-]+/[\w.-]+#\d|(?<![\w\u2060])#\d")


def test_pr_body_has_no_ticket_text_and_has_marker() -> None:
    # Every input that could carry ticket text but is not part of the body: the spec's title
    # (the PR title, set apart), tests, risks and out-of-scope notes; the report's test list
    # and reviewer notes; each test run's output and error.
    tainted = spec(
        title=f"Fix {SENTINEL}",
        tests=[f"test {SENTINEL}"],
        risks=[f"risk {SENTINEL}"],
        out_of_scope=[f"later {SENTINEL}"],
    )
    report = _report(
        tests_added=[f"tests/test_retry.py::{SENTINEL}"],
        notes_for_reviewer=[f"note {SENTINEL}"],
    )
    runs = [
        TestRun(exit_code=0, duration_s=12.34, output_tail=f"1 passed {SENTINEL}"),
        TestRun(exit_code=1, duration_s=1.0, output_tail="", error=f"boom {SENTINEL}"),
    ]
    body = pr_body(tainted, report, runs, "maya", "SUP-1", "firstline:run=abcdefgh")
    assert SENTINEL not in body
    assert "Tests added" not in body and "Notes for reviewers" not in body
    assert body.endswith("firstline:run=abcdefgh")
    ordered = [
        "The retry counter is reset inside the loop",  # problem
        "modify webhooks/retry.py: Move the counter out of the loop",  # change list
        "create tests/test_retry.py: Cover three attempts",
        "Moved the counter out of the loop and added a test.",  # build summary
        "Run 1: passed (12.3 s)",  # test runs
        "Run 2: failed (1.0 s)",
        "Opened by Firstline from an approved spec; approved by maya",
        "Ticket: SUP-1",
        "firstline:run=abcdefgh",
    ]
    positions = [body.index(p) for p in ordered]
    assert positions == sorted(positions)


def test_pr_body_reports_each_test_run_outcome_without_output() -> None:
    runs = [
        TestRun(exit_code=0, duration_s=12.34, output_tail="all good"),
        TestRun(exit_code=1, duration_s=3.0, output_tail="AssertionError tail"),
        TestRun(exit_code=None, duration_s=300.0, output_tail="", timed_out=True),
    ]
    body = pr_body(spec(), _report(), runs, "maya", "SUP-1", "firstline:run=x")
    assert "Run 1: passed (12.3 s)" in body
    assert "Run 2: failed (3.0 s)" in body
    assert "Run 3: timed out (300.0 s)" in body
    assert "all good" not in body and "AssertionError" not in body


def test_pr_body_without_test_runs_says_so() -> None:
    body = pr_body(spec(), _report(), [], "maya", "SUP-1", "firstline:run=x")
    assert "No test runs." in body


def test_pr_body_pings_nobody_on_github() -> None:
    pinged = spec(
        problem="Reported by @octocat; see acme/widgets#12 and #7.",
        change=[
            PlannedChange(
                path="webhooks/@team/retry.py", action="modify", what="cc @acme-org/team"
            ),
        ],
    )
    body = pr_body(pinged, _report(summary="Fixes #9, thanks @hubot"), [], "maya", "SUP-1", "m")
    assert _PINGS.search(body) is None, body
    assert "@" + WORD_JOINER + "octocat" in body
    assert "acme/widgets" + WORD_JOINER + "#12" in body
    # Only the joiner was added: the text reads the same.
    assert "Reported by @octocat; see acme/widgets#12 and #7." in body.replace(WORD_JOINER, "")


# -- neutralize_mentions -------------------------------------------------------------------


def test_neutralize_mentions_breaks_handles_teams_and_issue_refs() -> None:
    text = "ping @octocat, (@acme-org/team) about acme/widgets#12, octo#3 and #7"
    out = neutralize_mentions(text)
    assert "@" + WORD_JOINER + "octocat" in out
    assert "(@" + WORD_JOINER + "acme-org/team)" in out
    assert "acme/widgets" + WORD_JOINER + "#12" in out
    assert "octo" + WORD_JOINER + "#3" in out
    assert WORD_JOINER + "#7" in out
    assert _PINGS.search(out) is None
    assert out.replace(WORD_JOINER, "") == text


def test_neutralize_mentions_leaves_emails_headings_and_colors() -> None:
    text = "mail a@example.com or ops+bot@example.com\n## Problem\ncolor: #fff; x = 1  # note"
    assert neutralize_mentions(text) == text


def test_neutralize_mentions_is_idempotent() -> None:
    once = neutralize_mentions("@octocat acme/widgets#12 #7")
    assert neutralize_mentions(once) == once
