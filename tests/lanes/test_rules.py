from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from firstline.case import Case
from firstline.config import ConfigError
from firstline.lanes.rules import RuleSet

EXAMPLE = Path(__file__).parents[2] / "context-packs" / "example-saas" / "routing.yaml"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def make_case(title: str = "Hello", body: str = "body", org: str | None = None) -> Case:
    return Case(
        source="fake", key="SUP-1", title=title, body=body, status="open", reporter_org=org,
        updated=T0,
    )  # fmt: skip


def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "routing.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def test_rules_yaml_loads_and_matches() -> None:
    rs = RuleSet.from_yaml(EXAMPLE)
    assert len(rs.rules) == 4
    outage = rs.match(make_case(title="Total OUTAGE in prod"))
    assert [r.then.priority for r in outage] == ["p1"]
    down = rs.match(make_case(title="Site is down for everyone"))
    assert [r.then.priority for r in down] == ["p1"]
    feat = rs.match(make_case(body="This is a feature request for dark mode"))
    assert [r.then.route for r in feat] == ["feature"]
    vip = rs.match(make_case(org="vip.example"))
    assert [r.then.labels for r in vip] == [["vip"]]
    spam = rs.match(make_case(title="Win a free prize now", body="click here"))
    assert spam and spam[-1].final and spam[-1].then.route == "spam"
    assert rs.match(make_case()) == []


def test_all_conditions_must_hold_and_match_stops_after_final(tmp_path: Path) -> None:
    rs = RuleSet.from_yaml(
        write(
            tmp_path,
            """
rules:
  - name: both
    when: {title_regex: "alpha", reporter_org: "x.example"}
    then: {labels: [a]}
  - name: stop
    when: {title_regex: "alpha"}
    then: {route: spam}
    final: true
  - name: after
    when: {title_regex: "alpha"}
    then: {labels: [z]}
""",
        )
    )
    assert [r.name for r in rs.match(make_case(title="alpha"))] == ["stop"]
    assert [r.name for r in rs.match(make_case(title="alpha", org="x.example"))] == ["both", "stop"]


@pytest.mark.parametrize(
    "text",
    [
        "rules: [",  # malformed YAML
        "rules:\n  - name: r\n    when: {title_regex: '('}\n    then: {labels: [a]}\n",  # bad regex
        "rules:\n  - name: r\n    when: {}\n    then: {labels: [a]}\n",  # no condition
        "rules:\n  - name: r\n    when: {title_regex: a}\n    then: {route: nope}\n",
        "rules:\n  - name: r\n    when: {title_regex: a}\n    then: {labels: [a]}\n    bogus: 1\n",
        "- just\n- a list\n",
    ],
)
def test_invalid_rules_raise_config_error(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError):
        RuleSet.from_yaml(write(tmp_path, text))


def test_missing_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        RuleSet.from_yaml(tmp_path / "nope.yaml")


def rule_set(tmp_path: Path, when: str) -> RuleSet:
    text = f"rules:\n  - name: r\n    when: {when}\n    then: {{labels: [a]}}\n"
    return RuleSet.from_yaml(write(tmp_path, text))


def test_previously_rejected_patterns_now_load_and_work(tmp_path: Path) -> None:
    rs = rule_set(tmp_path, "{title_regex: '(\\d{4}-\\d{2})+'}")
    assert len(rs.match(make_case(title="on 2026-01 or 2026-02"))) == 1


def test_catastrophic_pattern_times_out_as_no_match(tmp_path: Path) -> None:
    import time

    rs = rule_set(tmp_path, "{title_regex: '(a|a)+$'}")
    t = time.perf_counter()
    result = rs.evaluate(make_case(title="a" * 5000 + "b"))
    assert time.perf_counter() - t < 0.5
    assert result.rules == [] and result.timeouts == ["r"]
    assert rs.match(make_case(title="a" * 5000 + "b")) == []


def test_polynomial_pattern_is_bounded(tmp_path: Path) -> None:
    import time

    rs = rule_set(tmp_path, "{body_regex: '.*.*.*x'}")
    t = time.perf_counter()
    rs.evaluate(make_case(body="y" * 10_000))
    assert time.perf_counter() - t < 0.5


def test_timeout_in_one_rule_does_not_block_others(tmp_path: Path) -> None:
    rs = RuleSet.from_yaml(
        write(
            tmp_path,
            "rules:\n"
            "  - {name: slow, when: {title_regex: '(a|a)+$'}, then: {labels: [a]}}\n"
            "  - {name: ok, when: {title_regex: 'b$'}, then: {labels: [b]}}\n",
        )
    )
    result = rs.evaluate(make_case(title="a" * 5000 + "b"))
    assert [r.name for r in result.rules] == ["ok"] and result.timeouts == ["slow"]


def test_huge_body_matches_fast_and_only_first_10k_chars_count() -> None:
    import time

    rs = RuleSet.from_yaml(EXAMPLE)
    big = "x" * 1_000_000
    t = time.perf_counter()
    assert rs.match(make_case(body=big)) == []
    assert time.perf_counter() - t < 0.5
    assert rs.match(make_case(body=big + " feature request")) == []  # beyond the cap
    assert len(rs.match(make_case(body="feature request " + big))) == 1


def _timeouts_seen(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    import regex

    seen: list[float] = []
    real = regex.search

    def spy(*args: object, **kwargs: object) -> object:
        seen.append(kwargs["timeout"])  # type: ignore[arg-type]
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(regex, "search", spy)
    return seen


def test_evaluate_takes_a_per_call_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from firstline.lanes import rules

    rs = RuleSet.from_yaml(EXAMPLE)
    seen = _timeouts_seen(monkeypatch)
    rs.evaluate(make_case(title="outage"))
    assert seen and set(seen) == {rules.MATCH_TIMEOUT_S}  # live default unchanged
    seen.clear()
    rs.evaluate(make_case(title="outage"), timeout_s=5.0)
    assert seen and set(seen) == {5.0}
