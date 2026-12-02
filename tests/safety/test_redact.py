import re
import time
from datetime import UTC, datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from firstline.case import Case, Comment
from firstline.safety import redact as redact_mod
from firstline.safety import scrub as scrub_mod
from firstline.safety.redact import RedactionError, Redactor, find_matches

SECRET = b"test-secret"

SAMPLES = [
    ("EMAIL", "jane.doe@acme.example"),
    ("PHONE", "+1 415 555 0132"),
    ("PHONE", "(415) 555-0132"),
    ("PHONE", "+44 20 7946 0958"),
    ("SECRET", "sk-test-FAKEFAKEFAKE0000"),
    ("SECRET", "ghp_FAKEFAKEFAKEFAKEFAKE0000"),
    ("SECRET", "github_pat_FAKEFAKEFAKE0000"),
    ("SECRET", "xoxb-1234-FAKEFAKE"),
    ("SECRET", "xoxp-1234-FAKEFAKE"),
    ("SECRET", "AKIAFAKEFAKEFAKE0000"),
    ("SECRET", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"),
    ("CARD", "4111 1111 1111 1111"),
    ("CARD", "4111111111111111"),
    ("IP", "192.168.10.25"),
]


def test_placeholders_stable_within_case_and_differ_across_cases() -> None:
    a1 = Redactor("SUP-1", SECRET)
    a2 = Redactor("SUP-1", SECRET)
    b = Redactor("SUP-2", SECRET)
    text = "mail jane.doe@acme.example please"
    assert a1.redact(text) == a2.redact(text) == a1.redact(text)
    assert a1.redact(text) != b.redact(text)
    assert "jane.doe@acme.example" not in a1.redact(text)
    assert a1.redact(text).startswith("mail <EMAIL_")


@pytest.mark.parametrize(("kind", "value"), SAMPLES)
def test_each_kind_redacted(kind: str, value: str) -> None:
    r = Redactor("SUP-1", SECRET)
    out = r.redact(f"before {value} after")
    assert value not in out
    assert f"<{kind}_" in out
    assert value in r.originals
    assert out.startswith("before ") and out.endswith(" after")


def test_luhn_rejects_random_digits() -> None:
    r = Redactor("SUP-1", SECRET)
    assert r.redact("order 1234567890123 shipped") == "order 1234567890123 shipped"
    assert r.originals == frozenset()


@pytest.mark.parametrize(
    "text",
    [
        "Seen on 2026-12-01T10:20:30Z",
        "ticket SUP-12 and SUP-1234567",
        "version 1.2.3 and 10.0.1.2.3",
        "call 555-0132 ext",
        "year 2026 count 12345",
        "date 2026-12-01 and 12/01/2026",
    ],
)
def test_non_pii_left_alone(text: str) -> None:
    assert Redactor("SUP-1", SECRET).redact(text) == text


def test_redact_case_returns_copy_and_keeps_keys() -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    case = Case(
        source="jira",
        key="SUP-1",
        title="Help from jane.doe@acme.example",
        body="Key sk-test-FAKEFAKEFAKE0000 and IP 10.1.2.3",
        status="open",
        fields={"contact": "+1 415 555 0132", "tier": "gold"},
        comments=[Comment(id="c1", author_id="u1", body="mail bob@acme.example", created=now)],
        updated=now,
    )
    r = Redactor("SUP-1", SECRET)
    out = r.redact_case(case)
    assert out is not case
    assert "jane.doe@acme.example" in case.title
    assert "bob@acme.example" in case.comments[0].body
    assert "jane.doe" not in out.title
    assert "sk-test" not in out.body and "10.1.2.3" not in out.body
    assert "415" not in out.fields["contact"] and out.fields["tier"] == "gold"
    assert "bob@acme.example" not in out.comments[0].body
    assert out.key == "SUP-1" and out.comments[0].id == "c1" and out.comments[0].author_id == "u1"
    assert "bob@acme.example" in r.originals


_ATOM = st.sampled_from(
    [
        "jane.doe@acme.example",
        "sk-test-FAKEFAKEFAKE0000",
        "ghp_FAKEFAKEFAKEFAKEFAKE0000",
        "AKIAFAKEFAKEFAKE0000",
        "192.168.1.1",
        "4111 1111 1111 1111",
        "+44 20 7946 0958",
    ]
)
_FILLER = st.text(alphabet="abc xyz.,;:!-\n", max_size=30)


@settings(max_examples=200, derandomize=True)
@given(parts=st.lists(st.tuples(_FILLER, _ATOM), max_size=5), tail=_FILLER)
def test_redact_idempotent(parts: list[tuple[str, str]], tail: str) -> None:
    text = "".join(f"{f} {a} " for f, a in parts) + tail
    r = Redactor("SUP-1", SECRET)
    once = r.redact(text)
    assert r.redact(once) == once


@settings(max_examples=200, derandomize=True)
@given(parts=st.lists(st.tuples(_FILLER, _ATOM), min_size=1, max_size=5), tail=_FILLER)
def test_no_pattern_survives(parts: list[tuple[str, str]], tail: str) -> None:
    text = "".join(f"{f} {a} " for f, a in parts) + tail
    out = Redactor("SUP-1", SECRET).redact(text)
    for _, atom in parts:
        assert atom not in out


@pytest.mark.parametrize(
    ("text", "card"),
    [
        ("card 4111 1111 1111 1111 123 cvv", "4111 1111 1111 1111"),
        ("card 4111111111111111 12/26", "4111111111111111"),
        ("4111-1111-1111-1111 0", "4111-1111-1111-1111"),
    ],
)
def test_card_followed_by_digit_groups_redacted(text: str, card: str) -> None:
    r = Redactor("SUP-1", SECRET)
    out = r.redact(text)
    assert re.sub(r"\D", "", card) not in re.sub(r"\D", "", out)
    assert "<CARD_" in out
    assert any(re.sub(r"\D", "", card) in re.sub(r"\D", "", o) for o in r.originals)


def test_unicode_evasion_redacted() -> None:
    for evaded in ["jane.doe\u200b@acme.example", "jane.doe\uff20acme.example"]:
        out = Redactor("SUP-1", SECRET).redact(f"mail {evaded} now")
        assert "<EMAIL_" in out and "jane" not in out and "acme" not in out


def test_empty_secret_rejected() -> None:
    with pytest.raises(ValueError):
        Redactor("SUP-1", b"")


def test_patterns_do_not_blow_up_on_adversarial_input() -> None:
    inputs = [
        "a" * 100_000,
        "eyJ" * 33_333,
        "1 " * 50_000,
        "+1" * 50_000,
        "1." * 50_000,
        "0" * 100_000,
        "@" * 100_000,
        "http://" * 14_000,
        "[~" * 50_000,
        "<!" * 50_000,
    ]
    patterns = [p for _, p, _ in redact_mod._DETECTORS]  # pyright: ignore[reportPrivateUsage]
    patterns += [scrub_mod._MENTION, scrub_mod._URL]  # pyright: ignore[reportPrivateUsage]
    for pat in patterns:
        for text in inputs:
            start = time.perf_counter()
            for _ in pat.finditer(text):
                pass
            assert time.perf_counter() - start < 0.5, (pat.pattern[:40], text[:6])


JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"


def test_round2_chained_emails_both_redacted() -> None:
    r = Redactor("SUP-1", SECRET)
    out = r.redact("a@b.example_c@d.example")
    assert "b.example" not in out and "d.example" not in out
    # Ruling N: a chained run is redacted whole as one EMAIL span.
    assert "a@b.example_c@d.example" in r.originals


def test_round2_zero_width_glued_secret_redacted() -> None:
    r = Redactor("SUP-1", SECRET)
    out = r.redact("x\u200bsk-test-FAKEFAKEFAKE0000")
    assert "sk-test" not in out and "FAKEFAKE" not in out
    assert "sk-test-FAKEFAKEFAKE0000" in r.originals


@pytest.mark.parametrize("prefix", ["token_", "tok-"])
def test_round2_jwt_after_separator_redacted(prefix: str) -> None:
    out = Redactor("SUP-1", SECRET).redact(f"{prefix}{JWT}")
    assert "eyJ" not in out and "<SECRET_" in out


def test_round2_more_adversarial_inputs() -> None:
    inputs = [
        "sk-" * 33_333,
        "ghp_" * 25_000,
        "a." * 50_000,
        "a@" * 50_000,
        "eyJ" + "a" * 100_000,
        "eyJ.eyJ." * 14_000,
        "a@a." * 25_000,
    ]
    patterns = [p for _, p, _ in redact_mod._DETECTORS]  # pyright: ignore[reportPrivateUsage]
    for pat in patterns:
        for text in inputs:
            start = time.perf_counter()
            for _ in pat.finditer(text):
                pass
            assert time.perf_counter() - start < 0.5, (pat.pattern[:40], text[:6])


_JOIN = st.sampled_from(["", " ", "\u200b", "_", "\u200b "])


@settings(max_examples=200, derandomize=True)
@given(parts=st.lists(st.tuples(_JOIN, _ATOM), min_size=1, max_size=5))
def test_round3_idempotent_with_glued_atoms(parts: list[tuple[str, str]]) -> None:
    text = "".join(j + a for j, a in parts)
    r = Redactor("SUP-1", SECRET)
    once = r.redact(text)  # RedactionError is not acceptable here (ruling N)
    assert find_matches(once) == []
    assert r.redact(once) == once


def test_round3_jwt_with_huge_payload_fully_redacted() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9." + "eyJ" + "a" * 10_000 + ".c2lnbmF0dXJl"
    r = Redactor("SUP-1", SECRET)
    out = r.redact(f"auth {jwt} end")
    assert out.startswith("auth <SECRET_") and out.endswith("> end")
    assert jwt in r.originals


def test_round3_long_email_local_part_fully_redacted() -> None:
    email = "a" * 80 + "@acme.example"
    r = Redactor("SUP-1", SECRET)
    out = r.redact(f"mail {email} now")
    assert "aaa" not in out and "acme" not in out
    assert email in r.originals


def test_round3_chained_emails() -> None:
    out = Redactor("SUP-1", SECRET).redact("a@b.example_c@d.example")
    assert "example" not in out and "@" not in out


def test_round3_phone_then_card_idempotent() -> None:
    r = Redactor("SUP-1", SECRET)
    once = r.redact("+44 20 7946 0958 4111 1111 1111 1111")
    assert find_matches(once) == []
    assert r.redact(once) == once


def test_round3_unreplaceable_value_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(text: str, kinds: frozenset[str] | None = None) -> list[tuple[int, int, str]]:
        # A detector that always finds something: the passes never reach a fixpoint.
        return [(0, 1, "EMAIL")] if text else []

    monkeypatch.setattr(redact_mod, "_candidates", fake)
    with pytest.raises(RedactionError):
        Redactor("SUP-1", SECRET).redact("abcd")


def test_round3_many_distinct_emails_is_fast() -> None:
    # 1,900 addresses stays under the 2,000-originals cap (ruling Q).
    text = " ".join(f"user{i}@acme.example" for i in range(1_900))
    assert len(text) < 200_000
    start = time.perf_counter()
    out = Redactor("SUP-1", SECRET).redact(text)
    assert time.perf_counter() - start < 1.5
    assert "@" not in out


# ---- Round 4 (ruling N): position-mapped, fail-closed redaction ----

ZWSP, ZWJ, BOM, SHY = "\u200b", "\u200d", "\ufeff", "\u00ad"


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


@pytest.mark.parametrize(
    ("text", "forbidden", "forbidden_digits"),
    [
        (
            f"{ZWSP}AKIAFAKEFAKEFAKE0000{ZWJ}4111 1111 1111 1111, "
            f"AKIAFAKEFAKEFAKE0000 4111 1111 1111 1111{ZWSP}",
            ["AKIA", "FAKE", "1111"],
            ["4111111111111111"],
        ),
        (f"{ZWJ}192.168.1.1{ZWSP}192.168.1.1\n192.168.1.1", ["192", "168"], []),
        (
            f"AKIAFAKEFAKEFAKE0000{ZWSP}4111111111111111 then AKIAFAKEFAKEFAKE0000",
            ["AKIA", "FAKE", "1111"],
            ["4111111111111111"],
        ),
    ],
)
def test_round4_c1_glued_copy_next_to_unglued_copy(
    text: str, forbidden: list[str], forbidden_digits: list[str]
) -> None:
    out = Redactor("SUP-1", SECRET).redact(text)
    for f in forbidden:
        assert f not in out, (f, out)
    for d in forbidden_digits:
        assert d not in _digits(out), (d, out)


@pytest.mark.parametrize(
    ("text", "forbidden_digits", "forbidden"),
    [
        (
            "\uff14\uff11\uff11\uff11 \uff11\uff11\uff11\uff11 \uff11\uff11\uff11\uff11 "
            "\uff11\uff11\uff11\uff11",
            ["4111111111111111"],
            [],
        ),
        ("call \uff10\uff11\uff12-\uff13\uff14\uff15-\uff16\uff17\uff18\uff19", ["0123456789"], []),
        (f"+44 20{ZWSP}7946 0958", ["2079460958"], []),
        (f"4111{ZWSP}1111 1111 1111", ["4111111111111111"], []),
        (f"4111{SHY}1111{SHY}1111{SHY}1111", ["4111111111111111"], []),
        (f"+1 415 555 0132{ZWSP}10.1.2.3", ["4155550132"], ["1.2.3", "10.1"]),
    ],
)
def test_round4_ordinary_inputs_redact_without_error(
    text: str, forbidden_digits: list[str], forbidden: list[str]
) -> None:
    r = Redactor("SUP-1", SECRET)
    out = r.redact(text)
    for d in forbidden_digits:
        assert d not in _digits(out), (d, out)
    for f in forbidden:
        assert f not in out, (f, out)
    assert r.redact(out) == out


def test_round4_overlapping_spans_are_merged() -> None:
    merge = redact_mod._merge  # pyright: ignore[reportPrivateUsage]
    assert merge([(0, 10, "PHONE"), (5, 30, "SECRET")]) == [(0, 30, "SECRET")]
    assert merge([(5, 30, "IP"), (0, 10, "CARD"), (40, 45, "EMAIL")]) == [
        (0, 30, "CARD"),
        (40, 45, "EMAIL"),
    ]


def test_round4_glued_jwt_redacted() -> None:
    out = Redactor("SUP-1", SECRET).redact(f"x{JWT} and 7{JWT}")
    assert "eyJ" not in out and "c2lnbmF0dXJl" not in out and "<SECRET_" in out


def test_round4_input_cap() -> None:
    with pytest.raises(RedactionError):
        Redactor("SUP-1", SECRET).redact("a" * 200_001)


_ADVERSARIAL_UNITS = ["a", "a@", "a@a.", "eyJ", "-eyJ", "_eyJ", "eyJ.eyJ.", "sk-", "1", "a\u200b"]


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS)
def test_round4_redact_and_scrub_are_linear(unit: str) -> None:
    text = (unit * (100_000 // len(unit) + 1))[:100_000]
    start = time.perf_counter()
    Redactor("SUP-1", SECRET).redact(text)
    assert time.perf_counter() - start < 0.5, ("redact", unit)
    start = time.perf_counter()
    scrub_mod.scrub(text, originals=frozenset())
    assert time.perf_counter() - start < 0.5, ("scrub", unit)


_R4_ATOMS = [
    "jane.doe@acme.example",
    "bob@acme.example",
    "sk-test-FAKEFAKEFAKE0000",
    "ghp_FAKEFAKEFAKEFAKEFAKE0000",
    "AKIAFAKEFAKEFAKE0000",
    JWT,
    "192.168.1.1",
    "10.1.2.3",
    "4111 1111 1111 1111",
    "4111111111111111",
    "+44 20 7946 0958",
    "(415) 555-0132",
]
_R4_JOIN = st.sampled_from([" ", "\n", ZWSP, ZWJ, BOM, SHY])


@settings(max_examples=300, derandomize=True)
@given(
    parts=st.lists(st.tuples(_R4_JOIN, st.sampled_from(_R4_ATOMS)), min_size=1, max_size=6),
    repeat=st.integers(min_value=1, max_value=2),
)
def test_round4_no_atom_survives_any_glue(parts: list[tuple[str, str]], repeat: int) -> None:
    text = "".join(j + a for j, a in parts) * repeat
    r = Redactor("SUP-1", SECRET)
    out = r.redact(text)  # RedactionError is a failure here
    for _, atom in parts:
        assert atom not in out, (atom, text, out)
    assert r.redact(out) == out


# ---- Round 5 (ruling Q) ----


def test_round5_card_glued_to_preceding_digits() -> None:
    out = Redactor("SUP-1", SECRET).redact("x 100194111111111111111 y")
    assert out.startswith("x <CARD_") and out.endswith("> y"), out
    assert "1111" not in out


def test_round5_card_after_any_digit_prefix() -> None:
    for p in range(1, 2001):
        out = Redactor("SUP-1", SECRET).redact(f"x {p}4111111111111111 y")
        assert out.endswith("> y") and "1111111111111111" not in out, (p, out)


@pytest.mark.parametrize(
    "phone", ["+ 44 20 7946 0958", "+(44) 20 7946 0958", "+44 (0)20 7946 0958"]
)
def test_round5_intl_phone_separator_forms(phone: str) -> None:
    r = Redactor("SUP-1", SECRET)
    out = r.redact(f"call {phone} now")
    assert "7946" not in out and "0958" not in out and "<PHONE_" in out, out
    assert out.startswith("call <PHONE_") and out.endswith("> now"), out


def test_round5_originals_cap() -> None:
    fields = {
        f"f{f}": " ".join(f"aaaaaaaa{f}x{i}@x.example" for i in range(1_400)) for f in range(20)
    }
    case = Case(
        source="jira",
        key="SUP-1",
        title="t",
        body="b",
        status="open",
        fields=fields,
        comments=[],
        updated=datetime(2026, 12, 1, tzinfo=UTC),
    )
    start = time.perf_counter()
    with pytest.raises(RedactionError):
        Redactor("SUP-1", SECRET).redact_case(case)
    assert time.perf_counter() - start < 3


def test_round5_sweep_linear_with_shared_prefix() -> None:
    emails = [f"aaaaaaaax{i}@x.example" for i in range(1_900)]
    fields = {f"f{f}": " ".join(emails[f:] + emails[:f]) for f in range(20)}
    case = Case(
        source="jira",
        key="SUP-1",
        title="t",
        body="b",
        status="open",
        fields=fields,
        comments=[],
        updated=datetime(2026, 12, 1, tzinfo=UTC),
    )
    start = time.perf_counter()
    out = Redactor("SUP-1", SECRET).redact_case(case)
    assert time.perf_counter() - start < 3
    assert all("@" not in v for v in out.fields.values())


@pytest.mark.parametrize("prefix", ["gho_", "ghu_", "ghs_", "ghr_", "ghp_"])
def test_redacts_all_github_token_prefixes(prefix: str) -> None:
    value = prefix + "FAKEFAKEFAKEFAKEFAKE0000"
    r = Redactor("SUP-1", SECRET)
    out = r.redact(f"before {value} after")
    assert value not in out
    assert "<SECRET_" in out
    assert value in r.originals
