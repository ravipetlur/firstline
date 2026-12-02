import pytest

from firstline.safety.redact import Redactor
from firstline.safety.scrub import ScrubResult, scrub

NONE: frozenset[str] = frozenset()


def test_scrub_clean_text_ok() -> None:
    res = scrub("All good. See SUP-12 and version 1.2.3, example.com is fine.", originals=NONE)
    assert isinstance(res, ScrubResult)
    assert res.ok and res.violations == ()
    assert res.text == "All good. See SUP-12 and version 1.2.3, example.com is fine."


@pytest.mark.parametrize(
    "text",
    [
        "ping @channel now",
        "@here",
        "@everyone",
        "<!here>",
        "<!channel>",
        "hi <@U12345AB>",
        "cc [~accountid:5b10a2844c20165700ede21g]",
        "<!everyone>",
        "<!subteam^S123ABC>",
        "cc [~jdoe]",
        "cc [~accountid: abc123]",
        "done.@channel",
        "(@here)",
        "ping \uff20channel",
    ],
)
def test_scrub_flags_mentions(text: str) -> None:
    res = scrub(text, originals=NONE)
    assert "mention" in res.violations and not res.ok


def test_scrub_flags_leaks() -> None:
    r = Redactor("SUP-1", b"s")
    r.redact("write jane.doe@acme.example")
    res = scrub("Reply to jane.doe@acme.example", originals=r.originals)
    assert "leak:EMAIL" in res.violations
    assert not res.ok


def test_scrub_leak_kind_for_other_originals() -> None:
    r = Redactor("SUP-1", b"s")
    r.redact("key sk-test-FAKEFAKEFAKE0000 ip 10.1.2.3 +1 415 555 0132 4111111111111111")
    for kind, value in [
        ("SECRET", "sk-test-FAKEFAKEFAKE0000"),
        ("IP", "10.1.2.3"),
        ("PHONE", "+1 415 555 0132"),
        ("CARD", "4111111111111111"),
    ]:
        assert f"leak:{kind}" in scrub(f"x {value} y", originals=r.originals).violations


def test_scrub_flags_new_pii() -> None:
    res = scrub("write bob@acme.example or sk-test-FAKEFAKEFAKE0000", originals=NONE)
    assert "pii:EMAIL" in res.violations and "pii:SECRET" in res.violations
    assert "pii:PHONE" in scrub("call +44 20 7946 0958", originals=NONE).violations
    assert "pii:CARD" in scrub("pay 4111 1111 1111 1111", originals=NONE).violations


def test_scrub_ignores_placeholders() -> None:
    r = Redactor("SUP-1", b"s")
    red = r.redact("jane.doe@acme.example +1 415 555 0132 sk-test-FAKEFAKEFAKE0000 10.1.2.3")
    assert scrub(red, originals=NONE).ok


def test_scrub_link_allowlist() -> None:
    allowed = frozenset({"docs.example.com"})
    assert scrub("see https://docs.example.com/a", originals=NONE, allowed_hosts=allowed).ok
    assert scrub("see https://sub.docs.example.com/a", originals=NONE, allowed_hosts=allowed).ok
    bad = scrub("see https://evil.example.org/x?y=1", originals=NONE, allowed_hosts=allowed)
    assert bad.violations == ("link:evil.example.org",)
    assert (
        "link:notdocs.example.com"
        in scrub("http://notdocs.example.com", originals=NONE, allowed_hosts=allowed).violations
    )
    assert (
        "link:docs.example.com.evil.io"
        in scrub(
            "http://docs.example.com.evil.io/", originals=NONE, allowed_hosts=allowed
        ).violations
    )
    assert "link:docs.example.com" in scrub("http://docs.example.com", originals=NONE).violations
    assert scrub("visit evil.example.org today", originals=NONE).ok


def test_scrub_dedupes_violations() -> None:
    res = scrub("@here @here", originals=NONE)
    assert res.violations == ("mention",)


def test_scrub_phone_leak_without_country_code() -> None:
    r = Redactor("SUP-1", b"s")
    r.redact("call +1 415 555 0132")
    assert "leak:PHONE" in scrub("call 4155550132", originals=r.originals).violations
    assert "leak:PHONE" in scrub("call (415) 555-0132", originals=r.originals).violations


def test_scrub_card_echo_is_leak() -> None:
    r = Redactor("SUP-1", b"s")
    r.redact("card 4111 1111 1111 1111 123 cvv")
    assert "leak:CARD" in scrub("card 4111 1111 1111 1111", originals=r.originals).violations


def test_scrub_unicode_evasion() -> None:
    r = Redactor("SUP-1", b"s")
    r.redact("jane.doe@acme.example")
    for evaded in ["jane.doe\u200b@acme.example", "jane.doe\uff20acme.example"]:
        v = scrub(f"mail {evaded}", originals=r.originals).violations
        assert "leak:EMAIL" in v
        assert "pii:EMAIL" in scrub(f"mail {evaded}", originals=NONE).violations


def test_scrub_returns_text_unchanged_even_with_unicode() -> None:
    t = "mail jane.doe\u200b@acme.example"
    assert scrub(t, originals=NONE).text == t


@pytest.mark.parametrize(
    "url",
    [
        "https:\\\\evil.example/x",
        "https:/evil.example/x",
        "http:\\evil.example",
        "http://docs.example.com@evil.example/",
        "http://docs.example.com\\@evil.example/",
        "http://user:pw@docs.example.com/",
    ],
)
def test_scrub_link_parser_differentials(url: str) -> None:
    allowed = frozenset({"docs.example.com"})
    v = scrub(f"see {url}", originals=NONE, allowed_hosts=allowed).violations
    assert any(x.startswith("link:") for x in v), (url, v)


def test_round2_mention_visible_only_in_raw_or_split_view() -> None:
    assert "mention" in scrub("hi x\u200b@channel", originals=NONE).violations
    assert scrub("hi x\u200b@channel", originals=NONE).text == "hi x\u200b@channel"


def test_round2_glued_secret_flagged_by_scrub() -> None:
    assert "pii:SECRET" in scrub("x\u200bsk-test-FAKEFAKEFAKE0000", originals=NONE).violations
