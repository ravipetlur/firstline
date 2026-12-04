import json
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from firstline.config import BudgetConfig
from firstline.llm.ledger import Ledger
from firstline.llm.types import BudgetExceeded, Usage
from firstline.store import open_db

D = Decimal
USAGE = Usage(10, 5)


def _ledger(mode: str = "enforce", day: str = "10", run: str = "8", now=None):  # type: ignore[no-untyped-def]
    conn = open_db(":memory:")
    now = now or datetime(2026, 12, 1, 12, tzinfo=UTC)
    budget = BudgetConfig(
        per_run_usd=D(run), per_day_usd=D(day), per_month_usd=D("1000"), mode=mode
    )  # type: ignore[arg-type]
    return conn, Ledger(conn, budget, clock=lambda: now)


def _settle(led: Ledger, rid: int, usd: str) -> None:
    led.settle(rid, D(usd), model="m", prompt_tag="t@1", prompt_sha="x", usage=USAGE)


def test_reserve_blocks_over_run_cap_even_essential() -> None:
    _, led = _ledger(mode="alert")
    led.reserve("r1", D("5"), essential=True)
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve("r1", D("3.01"), essential=True)
    assert ei.value.scope == "run"
    led.reserve("r2", D("3.01"), essential=True)  # other run is fine


def test_day_cap_enforced_for_nonessential() -> None:
    _, led = _ledger(day="10")
    led.reserve("r1", D("7"), essential=False)
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve("r2", D("3.5"), essential=False)
    assert ei.value.scope == "day"


def test_day_cap_alert_mode_only_audits() -> None:
    conn, led = _ledger(mode="alert", day="10")
    led.reserve("r1", D("7"), essential=False)
    led.reserve("r2", D("3.5"), essential=False)
    rows = conn.execute("SELECT detail_json FROM audit WHERE event='budget.alert'").fetchall()
    assert len(rows) == 1 and json.loads(rows[0]["detail_json"])["scope"] == "day"


def test_essential_passes_day_cap() -> None:
    conn, led = _ledger(day="10")
    led.reserve("r1", D("7"), essential=False)
    led.reserve("r2", D("3.5"), essential=True)
    assert conn.execute("SELECT COUNT(*) FROM audit WHERE event='budget.alert'").fetchone()[0] == 1


def test_reserve_settle_release_balance() -> None:
    _, led = _ledger()
    a = led.reserve("r1", D("2"), essential=False)
    b = led.reserve("r1", D("1"), essential=False)
    assert led.spent("day") == D("3")
    led.release(b)
    assert led.spent("day") == D("2")
    _settle(led, a, "0.5")
    assert led.spent("day") == D("0.5")
    assert led.spent("run", run_id="r1") == D("0.5")
    assert led.spent("month") == D("0.5")


def test_day_and_month_windows_utc() -> None:
    conn = open_db(":memory:")
    budget = BudgetConfig()
    prev_day = Ledger(conn, budget, clock=lambda: datetime(2026, 11, 30, 23, 59, tzinfo=UTC))
    prev_day.settle(
        prev_day.reserve("r0", D("1"), essential=False),
        D("1"),
        model="m",
        prompt_tag="t@1",
        prompt_sha="x",
        usage=USAGE,
    )
    now = Ledger(conn, budget, clock=lambda: datetime(2026, 12, 1, 0, 1, tzinfo=UTC))
    assert now.spent("day") == D("0")
    assert now.spent("month") == D("0")
    assert prev_day.spent("month") == D("1")


def test_settle_records_usage_and_fallback() -> None:
    conn, led = _ledger()
    rid = led.reserve("r1", D("1"), essential=True)
    led.settle(
        rid,
        D("0.25"),
        model="m",
        prompt_tag="t@1",
        prompt_sha="abc",
        usage=Usage(1, 2, 3, 4),
        fallback="haiku",
    )
    row = conn.execute("SELECT * FROM ledger WHERE id=?", (rid,)).fetchone()
    assert (row["status"], row["actual_usd"], row["prompt_sha"], row["fallback"]) == (
        "settled",
        "0.25",
        "abc",
        "haiku",
    )
    assert (row["input_tokens"], row["output_tokens"]) == (1, 2)
    assert (row["cache_read_tokens"], row["cache_write_tokens"]) == (3, 4)
    assert row["essential"] == 1


@pytest.mark.parametrize("est", ["-1", "-0.000001"])
def test_reserve_rejects_negative_estimate(est: str) -> None:
    _, led = _ledger()
    with pytest.raises(ValueError):
        led.reserve("r1", D(est), essential=True)


def test_settle_rejects_negative_actual() -> None:
    _, led = _ledger()
    rid = led.reserve("r1", D("1"), essential=False)
    with pytest.raises(ValueError):
        _settle(led, rid, "-0.5")


def test_settle_and_release_reject_unknown_or_closed_reservation() -> None:
    _, led = _ledger()
    with pytest.raises(ValueError):
        led.release(999)
    with pytest.raises(ValueError):
        _settle(led, 999, "1")
    rid = led.reserve("r1", D("1"), essential=False)
    _settle(led, rid, "1")
    with pytest.raises(ValueError):
        led.release(rid)
    with pytest.raises(ValueError):
        _settle(led, rid, "1")


def test_release_stale(tmp_path) -> None:  # type: ignore[no-untyped-def]
    conn = open_db(":memory:")
    t = [datetime(2026, 12, 1, 8, tzinfo=UTC)]
    led = Ledger(conn, BudgetConfig(), clock=lambda: t[0])
    old = led.reserve("r1", D("1"), essential=False)
    done = led.reserve("r1", D("1"), essential=False)
    _settle(led, done, "0.5")
    t[0] = datetime(2026, 12, 1, 10, tzinfo=UTC)
    fresh = led.reserve("r2", D("1"), essential=False)
    assert led.release_stale(timedelta(hours=1)) == 1
    st = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM ledger")}
    assert st == {old: "released", done: "settled", fresh: "reserved"}
    assert (
        conn.execute("SELECT COUNT(*) FROM audit WHERE event='budget.release_stale'").fetchone()[0]
        == 1
    )


def test_concurrent_reservations_cannot_both_pass_cap(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "f.db"
    open_db(path).close()
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    budget = BudgetConfig(per_run_usd=D("8"), per_day_usd=D("10"), per_month_usd=D("1000"))
    results: list[str] = []
    barrier = threading.Barrier(2)

    def worker(run_id: str) -> None:
        led = Ledger(open_db(path), budget, clock=lambda: now)
        barrier.wait()
        try:
            led.reserve(run_id, D("6"), essential=False)
            results.append("ok")
        except BudgetExceeded:
            results.append("blocked")

    ts = [threading.Thread(target=worker, args=(f"r{i}",)) for i in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(results) == ["blocked", "ok"]


def _budget_ledger(mode: str, day: str, month: str):  # type: ignore[no-untyped-def]
    conn = open_db(":memory:")
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)
    budget = BudgetConfig(per_run_usd=D("8"), per_day_usd=D(day), per_month_usd=D(month), mode=mode)  # type: ignore[arg-type]
    return conn, Ledger(conn, budget, clock=lambda: now)


def test_enforce_blocks_essential_past_twice_day_cap() -> None:
    _, led = _budget_ledger("enforce", day="10", month="1000")
    led.reserve("r1", D("7"), essential=True)
    led.reserve("r2", D("7"), essential=True)  # 14: past the day cap, alert only
    led.reserve("r3", D("6"), essential=True)  # 20: exactly 2x, still allowed
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve("r4", D("0.01"), essential=True)
    assert ei.value.scope == "day"


def test_enforce_blocks_essential_past_month_cap() -> None:
    _, led = _budget_ledger("enforce", day="100", month="10")
    led.reserve("r1", D("7"), essential=True)
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve("r2", D("3.5"), essential=True)
    assert ei.value.scope == "month"


def test_alert_mode_never_blocks_essential_on_day_or_month() -> None:
    conn, led = _budget_ledger("alert", day="10", month="15")
    for i in range(4):
        led.reserve(f"r{i}", D("7"), essential=True)  # 28: past 2x day and the month cap
    assert conn.execute("SELECT COUNT(*) FROM audit WHERE event='budget.alert'").fetchone()[0] > 0


def test_zero_estimate_allowed_negative_and_nonfinite_rejected() -> None:
    conn, led = _ledger()
    rid = led.reserve("r1", D(0), essential=False)
    _settle(led, rid, "0")
    assert conn.execute("SELECT status FROM ledger").fetchone()["status"] == "settled"
    for bad in (D("-0.01"), D("NaN"), D("Infinity")):
        with pytest.raises(ValueError):
            led.reserve("r1", bad, essential=False)


def test_stage_cap_overrides_global_per_run() -> None:
    _, led = _ledger(run="1")
    with pytest.raises(BudgetExceeded):
        led.reserve("inv-0", D("2"), essential=False)  # the global per-run cap still applies
    led.reserve("inv-1", D("2"), essential=False, per_run_cap=D("2"))
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve("inv-1", D("0.01"), essential=False, per_run_cap=D("2"))
    assert ei.value.scope == "run"


def test_stage_cap_can_be_lower_than_global_per_run() -> None:
    _, led = _ledger(run="8")
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve("inv-1", D("3"), essential=False, per_run_cap=D("2"))
    assert ei.value.scope == "run"


def test_stage_cap_does_not_lift_day_cap() -> None:
    _, led = _ledger(run="1", day="10")
    led.reserve("r1", D("9"), essential=False, per_run_cap=D("9"))
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve("inv-1", D("2"), essential=False, per_run_cap=D("2"))
    assert ei.value.scope == "day"


@pytest.mark.parametrize("cap", ["-1", "NaN", "Infinity"])
def test_stage_cap_must_be_finite_and_not_negative(cap: str) -> None:
    _, led = _ledger()
    with pytest.raises(ValueError):
        led.reserve("inv-1", D("0"), essential=False, per_run_cap=D(cap))


def test_runs_reserved_counts_runs_of_a_lane_whatever_their_outcome() -> None:
    conn, led = _ledger()
    conn.execute(
        "INSERT INTO jobs (id, source, key, revision, created_at) VALUES (1,'s','k','r','t')"
    )
    for run_id, lane in (("a", "investigate"), ("b", "investigate"), ("c", "triage")):
        conn.execute("INSERT INTO runs (run_id, job_id, lane) VALUES (?, 1, ?)", (run_id, lane))
    _settle(led, led.reserve("a", D("1"), essential=False), "0.5")
    led.release(led.reserve("b", D("1"), essential=False))
    led.reserve("b", D("1"), essential=False)  # a second reservation of the same run
    led.reserve("c", D("1"), essential=True)
    assert led.runs_reserved(lane="investigate") == 2
    assert led.runs_reserved(lane="triage") == 1
    assert led.runs_reserved(lane="assist") == 0


def test_runs_reserved_is_per_utc_day() -> None:
    conn = open_db(":memory:")
    t = [datetime(2026, 12, 1, 23, 59, tzinfo=UTC)]
    led = Ledger(conn, BudgetConfig(), clock=lambda: t[0])
    conn.execute(
        "INSERT INTO jobs (id, source, key, revision, created_at) VALUES (1,'s','k','r','t')"
    )
    conn.execute("INSERT INTO runs (run_id, job_id, lane) VALUES ('a', 1, 'investigate')")
    led.reserve("a", D("1"), essential=False)
    assert led.runs_reserved(lane="investigate") == 1
    t[0] = datetime(2026, 12, 2, 0, 1, tzinfo=UTC)
    assert led.runs_reserved(lane="investigate") == 0


def test_runs_reserved_leaves_out_only_released_runs_with_a_given_reason() -> None:
    """Investigate's daily cap: a run that released its reservation (nothing spent) and ended
    for one of `except_run_reasons` uses no slot. The same reason with a spend, another reason
    or none, still counts."""
    conn, led = _ledger()
    conn.execute(
        "INSERT INTO jobs (id, source, key, revision, created_at) VALUES (1,'s','k','r','t')"
    )
    runs = {
        "deferred": ("released", {"reason": "deferred: agent_provider_unavailable"}),
        "gave_up": ("released", {"reason": "agent_provider_unavailable"}),
        "gave_up_spent": ("settled", {"reason": "agent_provider_unavailable"}),
        "other_reason": ("released", {"reason": "agent_not_started"}),
        "failed": ("released", {"error": "PermanentError: repo unreachable"}),
        "open": ("reserved", {"reason": "agent_provider_unavailable"}),
    }
    for run_id, (how, output) in runs.items():
        conn.execute(
            "INSERT INTO runs (run_id, job_id, lane, output_json) VALUES (?, 1, 'investigate', ?)",
            (run_id, json.dumps(output)),
        )
        rid = led.reserve(run_id, D("1"), essential=False)
        if how == "released":
            led.release(rid)
        elif how == "settled":
            _settle(led, rid, "0.5")
    reasons = ("deferred: agent_provider_unavailable", "agent_provider_unavailable")
    assert led.runs_reserved(lane="investigate") == 6
    assert led.runs_reserved(lane="investigate", except_run_reasons=reasons) == 4
    assert led.runs_reserved(lane="investigate", except_run_reasons=reasons[:1]) == 5


def test_runs_reserved_without_released_counts_only_spent_or_open_runs() -> None:
    """The fix lanes' daily caps: a run whose reservation was released (a deferral, nothing
    spent) does not use a slot; investigate keeps counting every run that reserved."""
    conn, led = _ledger()
    conn.execute(
        "INSERT INTO jobs (id, source, key, revision, created_at) VALUES (1,'s','k','r','t')"
    )
    for run_id in ("a", "b", "c"):
        conn.execute(
            "INSERT INTO runs (run_id, job_id, lane) VALUES (?, 1, 'fix_build')", (run_id,)
        )
    _settle(led, led.reserve("a", D("1"), essential=False), "0.5")  # spent
    led.release(led.reserve("b", D("1"), essential=False))  # deferred: nothing spent
    led.reserve("c", D("1"), essential=False)  # open
    assert led.runs_reserved(lane="fix_build") == 3
    assert led.runs_reserved(lane="fix_build", include_released=False) == 2
