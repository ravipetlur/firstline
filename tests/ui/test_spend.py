"""The Spend screen: today and month against the caps, and where the money went."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from firstline.clock import utcnow
from firstline.config import FirstlineConfig
from firstline.store.db import iso
from firstline.ui.db import connect
from firstline.ui.queries.spend import SpendReport, spend_report

from .conftest import MakeClient


def _settled_total(db: Path) -> Decimal:
    conn = connect(db)
    try:
        rows = conn.execute("SELECT actual_usd FROM ledger WHERE status = 'settled'").fetchall()
        return sum((Decimal(str(r["actual_usd"])) for r in rows), Decimal(0))
    finally:
        conn.close()


def _insert(db: Path, status: str, est: str, actual: str | None, created: str) -> None:
    conn = connect(db)
    try:
        conn.execute(
            "INSERT INTO ledger (run_id, model, prompt_tag, status, est_usd, actual_usd,"
            " input_tokens, output_tokens, created_at) VALUES"
            " ('no-such-run', 'm-x', 'triage@1', ?, ?, ?, 10, 5, ?)",
            (status, est, actual, created),
        )
    finally:
        conn.close()


def _report(db: Path, cfg: FirstlineConfig) -> SpendReport:
    conn = connect(db)
    try:
        return spend_report(conn, cfg.llm.budget, utcnow())
    finally:
        conn.close()


def test_report_on_replay_db(db: Path, cfg: FirstlineConfig) -> None:
    report = _report(db, cfg)
    assert report.today == _settled_total(db) > 0
    assert {line.name for line in report.by_lane} <= {"triage", "assist"}
    assert sum((line.usd for line in report.by_lane), Decimal(0)) == report.today
    assert sum((line.usd for line in report.by_model), Decimal(0)) == report.today
    assert {line.name for line in report.by_model} == {cfg.llm.model}
    assert report.per_day == cfg.llm.budget.per_day_usd
    assert report.per_month == cfg.llm.budget.per_month_usd
    assert report.per_run == cfg.llm.budget.per_run_usd
    assert report.mode == cfg.llm.budget.mode
    assert report.month >= report.today


# A fixed "now" far from the replay fixtures, so their rows never fall in these windows.
NOW = datetime(2030, 6, 15, 12, 0, tzinfo=UTC)


def _report_at(db: Path, cfg: FirstlineConfig, now: datetime) -> SpendReport:
    conn = connect(db)
    try:
        return spend_report(conn, cfg.llm.budget, now)
    finally:
        conn.close()


def test_reservations_and_released(db: Path, cfg: FirstlineConfig) -> None:
    before = _report_at(db, cfg, NOW)
    created = iso(NOW - timedelta(hours=1))
    _insert(db, "reserved", "0.50", None, created)
    _insert(db, "released", "9.00", None, created)
    after = _report_at(db, cfg, NOW)
    assert after.today - before.today == Decimal("0.50")
    assert before.open_reservations == 0
    assert after.open_reservations == 1
    assert "unknown" in {line.name for line in after.by_lane}


def test_day_window(db: Path, cfg: FirstlineConfig) -> None:
    before = _report_at(db, cfg, NOW)
    assert before.by_day == []
    yesterday = NOW - timedelta(days=1)
    _insert(db, "settled", "1.00", "0.75", iso(yesterday))
    _insert(db, "settled", "1.00", "0.25", iso(NOW - timedelta(hours=1)))
    after = _report_at(db, cfg, NOW)
    assert after.today == Decimal("0.25")
    assert [line.name for line in after.by_day] == ["2030-06-15", "2030-06-14"]
    assert after.by_day[1].usd == Decimal("0.75")


def test_spend_page(db: Path, make_client: MakeClient) -> None:
    html = make_client(db).get("/spend").text
    assert "$" in html
    assert '<p class="cap-meter-label">Today</p>' in html
    assert '<p class="cap-meter-label">This month</p>' in html
    assert "of $40.00 today" in html
    assert "of $1,000.00 this month" in html
    view = html.split('<main id="main"', 1)[1].split("</main>", 1)[0]
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", view))
    assert "Per run: max $8.00" in text
    assert (
        "enforce: past a day or month cap, optional model calls stop; essential ones keep going"
        " up to twice the day cap, never past the month cap"
    ) in text
    for raw in ("per_day", "per_month", "per_run", "mode enforce"):
        assert raw not in view, raw


def test_spend_mode_copy_for_alert(db: Path, cfg: FirstlineConfig, make_client: MakeClient) -> None:
    budget = cfg.llm.budget.model_copy(update={"mode": "alert"})
    alert = cfg.model_copy(update={"llm": cfg.llm.model_copy(update={"budget": budget})})
    html = make_client(db, cfg=alert).get("/spend").text
    assert (
        "alert: day and month caps only raise an alert and calls continue;"
        " the per-run limit still stops a run"
    ) in html
    assert "optional model calls stop" not in html


def test_spend_tables_share_columns(db: Path, make_client: MakeClient) -> None:
    """The bar sits next to the spend, and the three tables use one column template."""
    html = make_client(db).get("/spend").text
    heads = re.findall(r'<table class="table spend-table">\s*<thead>(.*?)</thead>', html, re.S)
    columns = {tuple(re.findall(r"<th[^>]*>", head)) for head in heads}
    assert len(heads) == 3 and len(columns) == 1
    for row in re.findall(r"<tr>(.*?)</tr>", html, re.S):
        if "spend-bar-cell" in row:
            cells = re.findall(r"<td[^>]*>", row)
            assert cells[-2] == '<td class="spend-bar-cell">'


def test_spend_page_this_month_outside_the_window(
    db: Path, cfg: FirstlineConfig, make_client: MakeClient
) -> None:
    """On the 31st, spend on the 1st is outside the 30-day tables but still this month."""
    now = datetime(2030, 7, 31, 12, 0, tzinfo=UTC)
    _insert(db, "settled", "1.00", "0.75", iso(datetime(2030, 7, 1, 1, 0, tzinfo=UTC)))
    report = _report_at(db, cfg, now)
    assert report.by_day == [] and report.month == Decimal("0.75")
    html = make_client(db, clock=lambda: now).get("/spend").text
    assert "No model calls yet." not in html
    assert "$0.75 of $1,000.00 this month" in html
    assert "spend-table" not in html  # no empty tables


def test_spend_page_empty(empty_db: Path, make_client: MakeClient) -> None:
    resp = make_client(empty_db).get("/spend")
    assert resp.status_code == 200
    assert "No model calls yet." in resp.text
