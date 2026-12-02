from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from firstline.autonomy import ActionKind
from firstline.case import Case
from firstline.config import InvestigateConfig
from firstline.lanes.investigate import (
    RepoEntry,
    proposals,
    render_note,
    select_repos,
    validate_finding,
)
from firstline.lanes.triage import TriageVerdict
from firstline.ports.agent import Evidence, Finding

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def case(title: str = "Webhook retry broken", body: str = "Deliveries time out") -> Case:
    return Case(source="fake", key="SUP-1", title=title, body=body, status="open", updated=T0)


def verdict(route: str = "bug", labels: list[str] | None = None) -> TriageVerdict:
    return TriageVerdict(
        route=route,  # type: ignore[arg-type]
        priority="p2",
        labels=labels or [],
        confidence=0.9,
        rationale="r",
        source="rules",
    )


def entry(name: str, **match: list[str]) -> RepoEntry:
    return RepoEntry.model_validate({"name": name, "match": match})


def test_select_repos_scores_and_ties_by_catalog_order() -> None:
    entries = [
        entry("a", keywords=["webhook"]),
        entry("b", routes=["bug"], keywords=["Retry", "webhook"]),
        entry("c", keywords=["retry"]),
        entry("d", keywords=["nothing"]),
    ]
    got = select_repos(entries, case(), verdict(), 3)
    assert [e.name for e in got] == ["b", "a", "c"]  # b=3, then a=1, c=1 in catalog order
    assert [e.name for e in select_repos(entries, case(), verdict(), 1)] == ["b"]


def test_select_repos_none_match_logs_only() -> None:
    entries = [entry("a", keywords=["billing"]), entry("b", routes=["feature"])]
    assert select_repos(entries, case(), verdict(), 2) == []


def snap(tmp_path: Path) -> dict[str, Path]:
    root = tmp_path / "acme-api"
    (root / "src").mkdir(parents=True)
    (root / "src" / "hook.py").write_text("\n".join(f"line {i}" for i in range(1, 11)) + "\n")
    return {"acme-api": root}


def finding(
    *evidence: Evidence, confidence: str = "high", cause: str = "Retries stop early"
) -> Finding:
    return Finding(
        summary="s",
        likely_cause=cause,
        confidence=confidence,  # type: ignore[arg-type]
        evidence=list(evidence),
        what_to_check=["check the retry cap"],
        needs_engineering=True,
    )


def code(ref: str, detail: str = "why") -> Evidence:
    return Evidence(kind="code", ref=ref, detail=detail)


GOOD = code("acme-api:src/hook.py:L2-L5")


def run(
    ev: list[Evidence],
    tmp_path: Path,
    queries: set[str] | None = None,
    shas: set[str] | None = None,
):  # noqa: ANN202
    return validate_finding(finding(*ev), snap(tmp_path), queries or set(), shas or set())


def test_validate_keeps_good_and_single_line_refs(tmp_path: Path) -> None:
    cleaned, dropped = run([GOOD, code("acme-api:src/hook.py:L10")], tmp_path)
    assert len(cleaned.evidence) == 2 and dropped == []
    assert cleaned.confidence == "high"


def test_validate_drops_line_range_past_eof(tmp_path: Path) -> None:
    cleaned, dropped = run([GOOD, code("acme-api:src/hook.py:L8-L11")], tmp_path)
    assert [e.ref for e in cleaned.evidence] == [GOOD.ref]
    assert len(dropped) == 1


@pytest.mark.parametrize("rng", ["L5-L2", "L0-L3", "L0", "L3-L0"])
def test_validate_drops_reversed_and_zero_ranges(tmp_path: Path, rng: str) -> None:
    cleaned, dropped = run([GOOD, code(f"acme-api:src/hook.py:{rng}")], tmp_path)
    assert len(cleaned.evidence) == 1 and len(dropped) == 1


@pytest.mark.parametrize(
    "ref",
    [
        "other-repo:src/hook.py:L1-L2",
        "acme-api:src/missing.py:L1-L2",
        "acme-api:../outside.txt:L1",
        "acme-api:/etc/passwd:L1",
        "acme-api:src/../../x:L1",
        "garbage",
    ],
)
def test_validate_drops_unknown_repo_and_escaping_paths(tmp_path: Path, ref: str) -> None:
    cleaned, dropped = run([GOOD, code(ref)], tmp_path)
    assert len(cleaned.evidence) == 1 and len(dropped) == 1


def test_validate_drops_symlink_escape(tmp_path: Path) -> None:
    snaps = snap(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("a\nb\n")
    (snaps["acme-api"] / "src" / "link.txt").symlink_to(outside)
    cleaned, dropped = validate_finding(
        finding(GOOD, code("acme-api:src/link.txt:L1")), snaps, set(), set()
    )
    assert len(cleaned.evidence) == 1 and len(dropped) == 1


def test_validate_drops_unknown_sha(tmp_path: Path) -> None:
    ev = [GOOD, Evidence(kind="change", ref="abc1234", detail="d"),
          Evidence(kind="change", ref="deadbee", detail="d")]  # fmt: skip
    cleaned, dropped = run(ev, tmp_path, shas={"abc1234"})
    assert [e.ref for e in cleaned.evidence] == [GOOD.ref, "abc1234"]
    assert len(dropped) == 1


def test_validate_drops_uncalled_log_query(tmp_path: Path) -> None:
    ev = [GOOD, Evidence(kind="log", ref="errors_by_route@24h", detail="d"),
          Evidence(kind="log", ref="never_called", detail="d")]  # fmt: skip
    cleaned, dropped = run(ev, tmp_path, queries={"errors_by_route"})
    assert len(cleaned.evidence) == 2 and len(dropped) == 1


def test_validate_passes_kb_and_ticket_through(tmp_path: Path) -> None:
    ev = [Evidence(kind="kb", ref="webhook-retries", detail="d"),
          Evidence(kind="ticket", ref="SUP-9", detail="d")]  # fmt: skip
    cleaned, dropped = run(ev, tmp_path)
    assert cleaned.evidence == ev and dropped == []
    assert cleaned.confidence == "high"


def test_all_evidence_dropped_forces_low_and_marks_unverified(tmp_path: Path) -> None:
    cleaned, dropped = run([code("acme-api:src/hook.py:L1-L99")], tmp_path)
    assert cleaned.evidence == [] and dropped
    assert cleaned.confidence == "low"
    note = render_note(cleaned, "run1", verified=False)
    text = note.to_plain()
    assert "could not be verified" in text
    props = proposals(cleaned, "run1", InvestigateConfig(), key="SUP-7")
    assert props[0].note is not None and "could not be verified" in props[0].note.to_plain()
    assert len(props) == 1  # low confidence: no slack


def test_quote_guard_withholds_copied_detail_and_cause(tmp_path: Path) -> None:
    snaps = snap(tmp_path)
    src = snaps["acme-api"] / "src" / "hook.py"
    src.write_text(
        "def retry(attempt, limit): if attempt is greater than limit then stop retrying deliveries "
        "for this endpoint immediately and mark failed\nx\n"
    )
    copied = (
        "if attempt is greater than limit then stop retrying deliveries "
        "for this endpoint immediately"
    )
    f = finding(code("acme-api:src/hook.py:L1-L2", copied), code("acme-api:src/hook.py:L2", "ok"),
                cause=copied)  # fmt: skip
    cleaned, dropped = validate_finding(f, snaps, set(), set())
    assert [e.detail for e in cleaned.evidence] == ["ok"]
    assert copied not in cleaned.likely_cause
    assert cleaned.confidence == "low"
    assert len(dropped) == 2


def test_note_sections_order_and_marker() -> None:
    f = finding(GOOD, Evidence(kind="kb", ref="doc1", detail="kb says so"), confidence="medium")
    note = render_note(f, "run42", verified=True)
    assert [s.heading for s in note.sections] == ["Likely cause", "Evidence", "What to check"]
    assert "medium" in " ".join(note.sections[0].lines)
    assert "acme-api:src/hook.py:L2-L5" in " ".join(note.sections[1].lines)
    assert "http" not in note.to_plain()
    assert note.to_plain().endswith("firstline:run=run42")
    assert "could not be verified" not in note.to_plain()


@pytest.mark.parametrize(
    ("slack_when", "needs", "conf", "expect_slack"),
    [
        ("needs_engineering", True, "medium", True),
        ("needs_engineering", True, "high", True),
        ("needs_engineering", True, "low", False),
        ("needs_engineering", False, "high", False),
        ("never", True, "high", False),
    ],
)
def test_slack_only_when_needs_engineering_and_medium_or_high(
    slack_when: str, needs: bool, conf: str, expect_slack: bool
) -> None:
    f = finding(GOOD, confidence=conf).model_copy(update={"needs_engineering": needs})
    cfg = InvestigateConfig(slack_when=slack_when)  # type: ignore[arg-type]
    props = proposals(f, "r1", cfg, key="SUP-7")
    assert props[0].kind == ActionKind.INVESTIGATION_NOTE
    assert all(p.stage == "investigate" for p in props)
    assert all(p.run_id == "r1" for p in props)
    kinds = [p.kind for p in props]
    assert (ActionKind.SLACK_MESSAGE in kinds) is expect_slack
    for p in props:
        if p.slack:
            assert p.slack.link is None
            assert "@" not in p.slack.text and "http" not in p.slack.text
            assert p.slack.text.startswith("[SUP-7] Firstline investigated")


def test_slack_text_names_the_ticket_like_triage_and_stays_capped() -> None:
    f = finding(GOOD, confidence="high").model_copy(update={"summary": "x " * 400})
    [_, slack] = proposals(f, "r1", InvestigateConfig(), key="acme/widget-api#12")
    assert slack.slack is not None
    assert slack.slack.text.startswith("[acme/widget-api#12] ")
    assert len(slack.slack.text) <= 300


def test_validate_drops_ref_with_nul_byte(tmp_path: Path) -> None:
    cleaned, dropped = run([GOOD, code("acme-api:src/a\0b:L1")], tmp_path)
    assert len(cleaned.evidence) == 1 and len(dropped) == 1


def test_validate_drops_huge_line_number(tmp_path: Path) -> None:
    cleaned, dropped = run([GOOD, code("acme-api:src/hook.py:L" + "9" * 5000)], tmp_path)
    assert len(cleaned.evidence) == 1 and len(dropped) == 1
    assert all(len(d) <= 200 for d in dropped)


HOSTILE = [
    "https://x", "<@U1>", "@channel", "a" * 300, "id with space", "x://y",
    "evil.example.com/x", "example.com", "KB-1.evil.io", "a.b", "q:24h",
    "a.b/c#1", "evil.example.com/x#1", "acme/.hidden#1",
]  # fmt: skip


@pytest.mark.parametrize("kind", ["kb", "ticket", "log"])
@pytest.mark.parametrize("ref", HOSTILE)
def test_validate_drops_unsafe_kb_and_ticket_refs(tmp_path: Path, kind: str, ref: str) -> None:
    ev = [GOOD, Evidence(kind=kind, ref=ref, detail="d")]  # type: ignore[arg-type]
    cleaned, dropped = run(ev, tmp_path, queries=set(HOSTILE))
    assert [e.ref for e in cleaned.evidence] == [GOOD.ref]
    assert len(dropped) == 1
    assert dropped[0].startswith("unsafe ref") and len(dropped[0]) <= 120


def test_validate_accepts_well_formed_refs(tmp_path: Path) -> None:
    ev = [
        Evidence(kind="kb", ref="kb/webhook-retries.md", detail="d"),
        Evidence(kind="kb", ref="sso-setup", detail="d"),
        Evidence(kind="ticket", ref="SUP-12", detail="d"),
        Evidence(kind="ticket", ref="acme/api#34", detail="d"),
        Evidence(kind="ticket", ref="acme/api.v2#12", detail="d"),
        Evidence(kind="log", ref="errors_by_route@24h", detail="d"),
    ]
    cleaned, dropped = run(ev, tmp_path, queries={"errors_by_route"})
    assert cleaned.evidence == ev and dropped == []


def test_render_note_has_no_link_or_mention_from_refs(tmp_path: Path) -> None:
    ev = [GOOD] + [Evidence(kind="kb", ref=r, detail="d") for r in HOSTILE[:6]]
    ev.append(Evidence(kind="ticket", ref="SUP-9", detail="d"))
    cleaned, _ = run(ev, tmp_path)
    text = render_note(cleaned, "r1", verified=bool(cleaned.evidence)).to_plain()
    assert "http" not in text and "@" not in text and "<" not in text
    assert "SUP-9" in text


@pytest.mark.parametrize(
    ("content", "past_end"),
    [
        ("line 1\nline 2 \x0c tail\nline 3\n", "L4"),  # a form feed is not a line break
        ("line 1\nline 2 \x1c\x85  tail\nline 3", "L4"),  # nor are these
        ("line 1\rstill line 1\nline 2\n", "L3"),  # nor a lone carriage return
    ],
)
def test_code_ref_lines_are_counted_on_newlines_only(
    tmp_path: Path, content: str, past_end: str
) -> None:
    # The exporter and the CLI's Read number lines on "\n" only; so must the check, or a note
    # could cite a line that does not exist.
    snaps = snap(tmp_path)
    (snaps["acme-api"] / "src" / "odd.py").write_bytes(content.encode("utf-8"))
    last = int(past_end[1:]) - 1
    cleaned, dropped = validate_finding(
        finding(code(f"acme-api:src/odd.py:L{last}"), code(f"acme-api:src/odd.py:{past_end}")),
        snaps,
        set(),
        set(),
    )
    assert [e.ref for e in cleaned.evidence] == [f"acme-api:src/odd.py:L{last}"]
    assert len(dropped) == 1 and "past the end of the file" in dropped[0]
