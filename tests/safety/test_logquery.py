import pytest

from firstline.safety.logquery import (
    check_value,
    json_placeholders,
    render_json,
    render_text,
    text_placeholders,
)


@pytest.mark.parametrize("value", ["checkout", "api/v1 orders", "a.b:c@d+e=f,g-h_i"])
def test_check_value_accepts_allowlist(value: str) -> None:
    assert check_value(value, max_length=64, what="arg") == value


@pytest.mark.parametrize(
    "value",
    [
        'x" or 1=1',
        "x\\",
        "x`",
        "x}",
        "{x",
        "x|y",
        "(x)",
        "x*",
        "x?",
        "a\nb",
        "a\tb",
        "＂x",
        "é",
        "",
        "a" * 65,
    ],
)
def test_check_value_rejects_injection(value: str) -> None:
    with pytest.raises(ValueError, match="service") as info:
        check_value(value, max_length=64, what="service")
    if value:
        assert value not in str(info.value)


def test_text_placeholders_requires_quotes() -> None:
    assert text_placeholders('{app="${svc}"}') == {"svc"}
    for bad in [
        "{app=${svc}}",
        '{app="x${svc}"}',
        '{app="${svc}x"}',
        '{app="${Svc}"}',
        '{app="${svc"}',
        'service:""${s}""',
        'a "${s}" "x${t}"',
        '"${s}',
        "${s}",
    ]:
        with pytest.raises(ValueError):
            text_placeholders(bad)


def test_json_placeholders_rules() -> None:
    assert json_placeholders({"term": {"service.name": "${svc}"}}) == {"svc"}
    for bad in [
        {"term": {"m": "pre ${svc}"}},
        {"query_string": {"query": "${q}"}},
        {"bool": {"must": [{"wildcard": {"m": "${q}"}}]}},
    ]:
        with pytest.raises(ValueError):
            json_placeholders(bad)


def test_render_text_quotes_and_escapes() -> None:
    out = render_text('{app="${svc}"} |= "${text}"', {"svc": "checkout", "text": "a OR b"})
    assert out == '{app="checkout"} |= "a OR b"'
    assert render_text('{n="${n}"}', {"n": 5}) == '{n="5"}'
    with pytest.raises(ValueError):
        render_text('{app="${svc}"}', {"svc": 'x"} or {a="b'})
    with pytest.raises(ValueError):
        render_text('{app="${svc}"}', {})


def test_render_json_typed_values() -> None:
    template = {"bool": {"must": [{"term": {"s": "${svc}"}}, {"range": {"n": {"gte": "${n}"}}}]}}
    out = render_json(template, {"svc": "checkout", "n": 3})
    assert out == {"bool": {"must": [{"term": {"s": "checkout"}}, {"range": {"n": {"gte": 3}}}]}}
    assert template["bool"]["must"][0] == {"term": {"s": "${svc}"}}
    with pytest.raises(ValueError):
        render_json(template, {"svc": 'x"', "n": 1})


BAD_VALUES: list[object] = [{"query_string": {"query": "*"}}, ["x"], True, 1.5, None]


@pytest.mark.parametrize("bad", BAD_VALUES)
def test_render_text_rejects_non_scalar_values(bad: object) -> None:
    with pytest.raises(ValueError, match="string or integer"):
        render_text('{a="${q}"}', {"q": bad})  # type: ignore[dict-item]


@pytest.mark.parametrize("bad", BAD_VALUES)
def test_render_json_rejects_non_scalar_values(bad: object) -> None:
    with pytest.raises(ValueError, match="string or integer"):
        render_json({"bool": {"filter": ["${q}"]}}, {"q": bad})  # type: ignore[dict-item]


def test_tenant_is_a_separate_trusted_input() -> None:
    assert render_text('{t="${tenant}"}', {}, tenant="acme") == '{t="acme"}'
    assert render_json({"term": {"t": "${tenant}"}}, {}, tenant="acme") == {"term": {"t": "acme"}}
    with pytest.raises(ValueError):
        render_text('{t="${tenant}"}', {"tenant": "evil"}, tenant="acme")
    with pytest.raises(ValueError):
        render_json({"term": {"t": "${tenant}"}}, {"tenant": "evil"}, tenant="acme")
    with pytest.raises(ValueError):
        render_text('{t="${tenant}"}', {})
    with pytest.raises(ValueError):
        render_json({"term": {"t": "${tenant}"}}, {})
    with pytest.raises(ValueError):
        render_text('{t="${tenant}"}', {}, tenant='a"b')


# Final review, Task 2 F4: the scanner must see the template's string literals exactly as the
# query language does, or a placeholder it accepts renders outside a literal.
@pytest.mark.parametrize(
    "bad",
    [
        # A backslash outside a literal escapes the next character (Datadog), so `\"` never
        # opens one: this rendered `service:\"x OR tenant:other" x"`.
        'service:\\"${s}" x"',
        '\\"${s}"',
        'service:"a" \\"${s}"',
        'service:\\"x" "${s}"',
        # an escaped `$` hides a placeholder from the scan
        "service:\\${s}",
        'service:"${s}" \\${t}',
        # LogQL backtick raw strings: a `"` inside one desynchronises the scan
        '{app="a"} |~ `"` |= "abc"${s}""',
        '{app="a"} |~ `"` |= "${s}"',
        '{app="a"} |= `${s}`',
        '{app="a"} |~ `"level":"error"` |= "${s}"',
        '{app="a"} |= "${s}" |~ `x"',
    ],
)
def test_text_placeholders_reject_literals_the_scan_cannot_see(bad: str) -> None:
    with pytest.raises(ValueError):
        text_placeholders(bad)
    with pytest.raises(ValueError):
        render_text(bad, {"s": "x OR tenant:other", "t": "y"})


@pytest.mark.parametrize(
    ("template", "rendered"),
    [
        ('{app="a"} |~ `msg=` |= "${s}"', '{app="a"} |~ `msg=` |= "x"'),
        ('{app="a"} |~ `x\\` |= "${s}"', '{app="a"} |~ `x\\` |= "x"'),
        ('service:\\: "${s}"', 'service:\\: "x"'),
        ('service:\\\\ "${s}"', 'service:\\\\ "x"'),
        ('{app="a\\"b"} |= "${s}"', '{app="a\\"b"} |= "x"'),
        ('{app="a`b"} |= "${s}"', '{app="a`b"} |= "x"'),
    ],
)
def test_text_placeholders_accept_backticks_and_escapes(template: str, rendered: str) -> None:
    assert text_placeholders(template) == {"s"}
    assert render_text(template, {"s": "x"}) == rendered


def test_backtick_with_quote_is_fine_without_placeholders() -> None:
    # Nothing is substituted, so nothing can land outside a literal.
    assert text_placeholders('{app="a"} |~ `"level":"error"`') == set()
