"""The fix lane in the UI: pending specs, built changes and the `draft_pr` mode right now.

A spec waits for an approver while its `fix_specs` row is `pending`, whatever its drafting run
ended as (a run can fail after the spec was stored). A built change is a `draft_pr` outbox row
of a spec that was built: its redacted diff, test runs and report are on the build run named by
`fix_specs.build_run_id` (`runs.output_json`), each stored as `{"output": value}` or, when the
output scrub withheld it, `{"withheld": ..., "violations": [...]}`.

Everything here was redacted before it was stored, but it is model and test output: templates
render it escaped, never as markup.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, ClassVar

from firstline.autonomy import ActionKind, Mode, effective_mode
from firstline.config import FirstlineConfig
from firstline.eval.agreement import bar_mode, gather_evidence
from firstline.store.fixes import WITHDRAWABLE
from firstline.store.settings import SettingsStore
from firstline.ui.queries._util import (
    as_dict,
    as_lines,
    as_list,
    as_text,
    load_json,
    snapshot_text,
    spend_by_run,
)
from firstline.ui.queries.status import read_kill

SPEC_LIMIT = 100
WITHDRAWABLE_VALUES = frozenset(status.value for status in WITHDRAWABLE)
# `fix_pr` job states during which an "Open draft PR" click is waiting for the worker.
PR_JOB_WAITING = frozenset({"queued", "leased"})
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


# --- specs ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedChangeView:
    path: str
    action: str
    what: str


@dataclass(frozen=True)
class SpecView:
    """A stored spec as it reads. `withheld` lists the scrub's categories when the spec text
    was withheld (the row then holds the scrub's marker); a row with `{}` reads as empty."""

    title: str | None = None
    problem: str | None = None
    changes: list[PlannedChangeView] = field(default_factory=lambda: list[PlannedChangeView]())
    tests: list[str] = field(default_factory=lambda: list[str]())
    risks: list[str] = field(default_factory=lambda: list[str]())
    out_of_scope: list[str] = field(default_factory=lambda: list[str]())
    withheld: list[str] | None = None

    @property
    def empty(self) -> bool:
        return self.withheld is None and not (self.title or self.problem or self.changes)


def spec_view(raw: Mapping[str, Any]) -> SpecView:
    """`fix_specs.spec_json` as a `SpecView`. Never raises."""
    if "withheld" in raw:
        return SpecView(withheld=as_lines(raw.get("violations")) or ["scrub"])
    changes = [
        PlannedChangeView(
            path=as_text(c.get("path")),
            action=as_text(c.get("action")),
            what=as_text(c.get("what")),
        )
        for c in (as_dict(item) for item in as_list(raw.get("change")))
        if c.get("path")
    ]
    return SpecView(
        title=as_text(raw.get("title")) or None,
        problem=as_text(raw.get("problem")) or None,
        changes=changes,
        tests=as_lines(raw.get("tests")),
        risks=as_lines(raw.get("risks")),
        out_of_scope=as_lines(raw.get("out_of_scope")),
    )


@dataclass(frozen=True)
class SpecItem:
    """A pending fix spec in the Review Inbox."""

    is_spec: ClassVar[bool] = True

    spec_id: int
    source: str
    key: str
    revision: str
    repo: str
    run_id: str
    created_at: str
    spec: SpecView
    reasons: list[str]
    title: str | None  # the redacted ticket title, when one was kept
    excerpt: str | None
    withheld: bool
    cost_usd: Decimal  # what drafting the spec cost

    @property
    def item_id(self) -> str:
        return f"s{self.spec_id}"

    @property
    def headline(self) -> str:
        return self.spec.title or "Fix spec"


def pending_specs(conn: sqlite3.Connection, *, limit: int = SPEC_LIMIT) -> list[SpecItem]:
    """Up to `limit` specs waiting for an approver, oldest first."""
    rows = conn.execute(
        "SELECT * FROM fix_specs WHERE status = 'pending' ORDER BY created_at, id LIMIT ?",
        (limit,),
    ).fetchall()
    spend = spend_by_run(conn, (str(r["run_id"]) for r in rows))
    items: list[SpecItem] = []
    for row in rows:
        source, key, revision = (
            as_text(row["source"]),
            as_text(row["key"]),
            as_text(row["revision"]),
        )
        snap = snapshot_text(conn, source, key, revision)
        items.append(
            SpecItem(
                spec_id=int(row["id"]),
                source=source,
                key=key,
                revision=revision,
                repo=as_text(row["repo"]),
                run_id=as_text(row["run_id"]),
                created_at=as_text(row["created_at"]),
                spec=spec_view(load_json(row["spec_json"])),
                reasons=json_lines(row["reasons_json"]),
                title=snap.title,
                excerpt=snap.excerpt,
                withheld=snap.withheld,
                cost_usd=spend.get(as_text(row["run_id"]), Decimal(0)),
            )
        )
    return items


def json_lines(text: object) -> list[str]:
    """A JSON list of strings stored as text (`fix_specs.reasons_json`); anything else: []."""
    if not isinstance(text, str):
        return []
    try:
        return as_lines(json.loads(text))
    except ValueError:
        return []


# --- built changes -------------------------------------------------------------------------


@dataclass(frozen=True)
class DiffLine:
    """One line of a unified diff: `file` (a file's new path), `hunk`, `add`, `del`, `ctx` or
    `meta` (anything else). `marker` is the `+`/`-` gutter of a content line."""

    kind: str
    text: str
    marker: str = ""
    created: bool = False  # a `file` line for a new file


def parse_diff(text: str) -> list[DiffLine]:
    """Split a unified diff into lines to draw. Hunk lengths decide where a hunk ends, so a
    removed line that starts with `-- ` is never taken for a file header."""
    lines = text.splitlines()
    out: list[DiffLine] = []
    old_left = new_left = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        if old_left > 0 or new_left > 0:
            mark, body = line[:1], line[1:]
            if mark == "+":
                out.append(DiffLine("add", body, "+"))
                new_left -= 1
            elif mark == "-":
                out.append(DiffLine("del", body, "-"))
                old_left -= 1
            elif mark == "\\":
                out.append(DiffLine("meta", line))
            else:
                out.append(DiffLine("ctx", body, " "))
                old_left -= 1
                new_left -= 1
            i += 1
            continue
        hunk = _HUNK.match(line)
        if hunk is not None:
            old_left = int(hunk.group(1)) if hunk.group(1) is not None else 1
            new_left = int(hunk.group(2)) if hunk.group(2) is not None else 1
            out.append(DiffLine("hunk", line))
        elif line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            new = lines[i + 1][4:]
            out.append(
                DiffLine(
                    "file",
                    new[2:] if new.startswith("b/") else new,
                    created=line == "--- /dev/null",
                )
            )
            i += 1
        elif line.startswith("\\"):
            out.append(DiffLine("meta", line))
        elif line:
            out.append(DiffLine("meta", line))
        i += 1
    return out


@dataclass(frozen=True)
class TestRunView:
    __test__: ClassVar[bool] = False

    passed: bool
    exit_code: int | None
    duration_s: float | None
    timed_out: bool
    stopped: bool
    error: str | None
    output_tail: str | None

    @property
    def outcome(self) -> str:
        if self.passed:
            return "passed"
        if self.timed_out:
            return "timed out"
        if self.stopped:
            return "stopped"
        if self.error:
            return "error"
        return "failed"

    @property
    def summary(self) -> str:
        """`passed · exit 0 · 1.50s`."""
        parts = [self.outcome]
        if self.exit_code is not None:
            parts.append(f"exit {self.exit_code}")
        if self.duration_s is not None:
            parts.append(f"{self.duration_s:.2f}s")
        return " · ".join(parts)


def run_views(raw: object) -> list[TestRunView]:
    runs: list[TestRunView] = []
    for item in (as_dict(r) for r in as_list(raw)):
        exit_code = item.get("exit_code")
        duration = item.get("duration_s")
        runs.append(
            TestRunView(
                passed=item.get("passed") is True,
                exit_code=exit_code if isinstance(exit_code, int) else None,
                duration_s=float(duration) if isinstance(duration, int | float) else None,
                timed_out=item.get("timed_out") is True,
                stopped=item.get("stopped") is True,
                error=as_text(item.get("error")) or None,
                output_tail=as_text(item.get("output_tail")) or None,
            )
        )
    return runs


@dataclass(frozen=True)
class BuildReportView:
    summary: str
    tests_added: list[str]
    notes: list[str]


@dataclass(frozen=True)
class Stored:
    """A stored run part: its value, or the scrub's categories when it was withheld (`None`
    when the part is missing altogether)."""

    value: object = None
    withheld: list[str] | None = None


def stored_part(raw: object) -> Stored:
    part = as_dict(raw)
    if "withheld" in part:
        return Stored(withheld=as_lines(part.get("violations")) or ["scrub"])
    return Stored(value=part.get("output"))


@dataclass(frozen=True)
class BuildSummary:
    """What a build run stored: the redacted diff, the test runs and the report."""

    diff_text: str
    diff: list[DiffLine]
    diff_withheld: list[str] | None
    test_runs: list[TestRunView]
    test_runs_withheld: list[str] | None
    report: BuildReportView | None
    report_withheld: list[str] | None
    reasons: list[str]

    @property
    def files(self) -> int:
        return sum(1 for line in self.diff if line.kind == "file")

    @property
    def added(self) -> int:
        return sum(1 for line in self.diff if line.kind == "add")

    @property
    def removed(self) -> int:
        return sum(1 for line in self.diff if line.kind == "del")

    @property
    def passed_runs(self) -> int:
        return sum(1 for run in self.test_runs if run.passed)


def build_summary(output: Mapping[str, Any]) -> BuildSummary:
    """A build run's `output_json` (any shape; missing parts read as empty)."""
    diff = stored_part(output.get("diff"))
    runs = stored_part(output.get("test_runs"))
    report = stored_part(output.get("report"))
    diff_text = diff.value if isinstance(diff.value, str) else ""
    report_view: BuildReportView | None = None
    fields = as_dict(report.value)
    if fields:
        report_view = BuildReportView(
            summary=as_text(fields.get("summary")),
            tests_added=as_lines(fields.get("tests_added")),
            notes=as_lines(fields.get("notes_for_reviewer")),
        )
    reasons = stored_part(output.get("reasons"))
    return BuildSummary(
        diff_text=diff_text,
        diff=parse_diff(diff_text),
        diff_withheld=diff.withheld,
        test_runs=run_views(runs.value),
        test_runs_withheld=runs.withheld,
        report=report_view,
        report_withheld=report.withheld,
        reasons=as_lines(reasons.value),
    )


@dataclass(frozen=True)
class BuiltChange(BuildSummary):
    """A built spec's change, as the Review Inbox shows it on a `draft_pr` row."""

    spec_id: int
    outbox_id: int | None  # the spec's own draft_pr row
    status: str
    repo: str
    spec_title: str | None
    build_run_id: str | None
    cost_usd: Decimal  # what the build cost
    pr_approver: str | None  # who clicked "Open draft PR" on the spec's row, if anyone
    pr_job: str | None  # the revision's fix_pr job state, if there is one

    @property
    def waiting(self) -> bool:
        """A fix_pr job is queued or running: a click now would be refused."""
        return self.pr_job in PR_JOB_WAITING

    @property
    def openable(self) -> bool:
        """Built, and no fix_pr job is waiting (an earlier one that ended unopened is
        re-armed by a new click)."""
        return self.status == "built" and not self.waiting

    @property
    def withdrawable(self) -> bool:
        """An approver may withdraw the spec (the store refuses one whose PR is opening)."""
        return self.status in WITHDRAWABLE_VALUES


def built_change(conn: sqlite3.Connection, outbox_id: int) -> BuiltChange | None:
    """The built change a `draft_pr` row shows: the spec linked to the row
    (`fix_specs.outbox_id`), else, for a row a `fix_pr` job left behind (a resubmission),
    the spec of the same ticket revision. None when no spec was built for it."""
    spec = conn.execute(
        "SELECT * FROM fix_specs WHERE outbox_id = ? ORDER BY id DESC LIMIT 1", (outbox_id,)
    ).fetchone()
    if spec is None:
        row = conn.execute(
            "SELECT source, key, json_extract(payload_json, '$.revision') AS revision"
            " FROM outbox WHERE id = ? AND kind = ?",
            (outbox_id, ActionKind.DRAFT_PR.value),
        ).fetchone()
        if row is None or row["revision"] is None:
            return None
        spec = conn.execute(
            "SELECT * FROM fix_specs WHERE source = ? AND key = ? AND revision = ?"
            " ORDER BY id DESC LIMIT 1",
            (row["source"], row["key"], str(row["revision"])),
        ).fetchone()
    if spec is None or spec["build_run_id"] is None:
        return None
    build_run_id = str(spec["build_run_id"])
    run = conn.execute("SELECT output_json FROM runs WHERE run_id = ?", (build_run_id,)).fetchone()
    summary = build_summary(load_json(run["output_json"]) if run is not None else {})
    linked = spec["outbox_id"]
    approver = (
        conn.execute(
            "SELECT approver FROM fix_approvals WHERE outbox_id = ?", (int(linked),)
        ).fetchone()
        if linked is not None
        else None
    )
    job = conn.execute(
        "SELECT state FROM jobs WHERE source = ? AND key = ? AND revision = ? AND stage = 'fix_pr'",
        (spec["source"], spec["key"], spec["revision"]),
    ).fetchone()
    return BuiltChange(
        **vars(summary),
        spec_id=int(spec["id"]),
        outbox_id=None if linked is None else int(linked),
        status=as_text(spec["status"]),
        repo=as_text(spec["repo"]),
        spec_title=spec_view(load_json(spec["spec_json"])).title,
        build_run_id=build_run_id,
        cost_usd=spend_by_run(conn, [build_run_id]).get(build_run_id, Decimal(0)),
        pr_approver=None if approver is None else as_text(approver["approver"]),
        pr_job=None if job is None else as_text(job["state"]),
    )


# --- who may act, and the mode right now ---------------------------------------------------


def draft_pr_mode(conn: sqlite3.Connection, cfg: FirstlineConfig) -> Mode:
    """`draft_pr`'s effective mode now: the settings override (else the config), capped by
    either kill switch, and `auto` below the agreement bar acting as `suggest`, as Writeback
    reads it."""
    kind = ActionKind.DRAFT_PR
    configured = SettingsStore(conn).autonomy_mode(kind, cfg.autonomy[kind])
    mode = effective_mode(kind, configured, kill_switch=read_kill(conn, cfg).on)
    if mode is Mode.AUTO:
        mode = bar_mode(kind, mode, gather_evidence(conn, cfg.promotion.bars)[kind])
    return mode


def approver_refusal(user: str | None, cfg: FirstlineConfig, named_logins: bool) -> str | None:
    """Why this session cannot approve fixes (None: it can). `named_logins`: the UI holds at
    least one `ui.users` login token."""
    if user is not None and user in cfg.lanes.fix.approvers:
        return None
    if not named_logins:
        return (
            "Nobody can approve fixes yet: give approvers their own login (ui.users) and list"
            " them in lanes.fix.approvers."
        )
    if user is None:
        return "Only a named fix approver can do this. Sign in with your own token."
    return f"Only a named fix approver can do this. {user} is not in lanes.fix.approvers."
