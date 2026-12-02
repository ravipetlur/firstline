import time

import pytest
from contract.log_strategies import log_lines_with_sensitive
from hypothesis import given, settings

from firstline.safety import logmask
from firstline.safety.logmask import MAX_SAMPLE, MAX_TEMPLATE, UNPARSEABLE, mask_sample, template_of
from firstline.safety.redact import RedactionError, Redactor, find_matches


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "payment declined for order 81234 user buyer1@acme.example from 203.0.113.10",
            "payment declined for order <NUM> user <EMAIL> from <IP>",
        ),
        (
            "timeout after 3000ms calling https://billing.acme.example/v1/charges?token=tok1A9f8e7d6c5",
            "timeout after <NUM>ms calling <URL>",
        ),
        (
            "request 0b5e1c1e-8a4f-4e8e-9d55-2f1b7c3e9a10 completed in 12ms",
            "request <UUID> completed in <NUM>ms",
        ),
        ("cache miss key=sess_A1b2C3d4E5f6G7h8", "cache miss key=<ID>"),
        ("auth failed token sk-abcdefghijklmnop", "auth failed token <SECRET>"),
        ("retry 3 of 5 at 2026-12-01T08:05:00Z", "retry <NUM> of <NUM> at <TS>"),
        ("crc 0xDEADBEEF trace 9f8e7d6c5b4a3f2e", "crc <HEX> trace <HEX>"),
        ("peer 2001:db8::1 reset", "peer <IP> reset"),
        ("NullPointerException in OrderService", "NullPointerException in OrderService"),
        ("line one\nline two", "line one"),
        ("  a   b  ", "a b"),
        ("\n\n  second line wins\nthird", "second line wins"),
        ("host 10.1.2.3.4 down", "host <IP> down"),
        ("token ghp_x and xoxb-1 and AKIAshort", "token <TOKEN> and <TOKEN> and <TOKEN>"),
        ("abcdefghijklmnopqrstuvwxyzabcdefgh", "<TOKEN>"),
        ("aBcDeFgHiJkLmNoP", "<TOKEN>"),
    ],
)
def test_template_examples(message: str, expected: str) -> None:
    assert template_of(message) == expected


def test_template_groups_variants() -> None:
    a = "failed order 111 for a1@acme.example from 203.0.113.5 id 7f3a9c2e1b"
    b = "failed order 98765 for zed.9@acme.example from 198.51.100.77 id 00ff00ff11"
    assert template_of(a) == template_of(b)


@pytest.mark.parametrize(
    "message",
    ["x" * 100_000, "   ", "\x00\x01\x1b[31m", "日本語のエラー 123", "a​@acme.example"],
)
def test_template_of_pathological_inputs(message: str) -> None:
    out = template_of(message)
    assert isinstance(out, str)
    assert len(out) <= MAX_TEMPLATE
    if "@" in message:
        assert "@" not in out


@pytest.mark.parametrize(
    "message",
    ["1." * 50_000, "a:" * 50_000, "<" + "a" * 100_000, "0-" * 50_000, "<a" * 50_000],
)
def test_long_lines_finish_quickly(message: str) -> None:
    start = time.monotonic()
    assert len(template_of(message)) <= MAX_TEMPLATE
    mask_sample(message, Redactor("SUP-1", b"k"))
    assert time.monotonic() - start < 10


def test_template_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logmask, "_replace_detected", lambda text: text)
    assert template_of("mail buyer1@acme.example") == UNPARSEABLE


def test_mask_sample_uses_case_placeholders() -> None:
    r = Redactor("SUP-1", b"k")
    out = mask_sample("charge failed for buyer1@acme.example amount 42", r)
    assert out is not None
    assert "<EMAIL_" in out
    assert "amount 42" in out
    assert "buyer1@acme.example" in r.originals


def test_mask_sample_masks_identifiers() -> None:
    uuid = "0b5e1c1e-8a4f-4e8e-9d55-2f1b7c3e9a10"
    message = f"req {uuid} hex deadbeef12 key sess_A1b2C3d4E5f6G7h8 n 1234567 ip 10.1.2.3.4"
    out = mask_sample(message, Redactor("SUP-1", b"k"))
    assert out is not None
    for leaked in (uuid, "deadbeef12", "sess_A1b2C3d4E5f6G7h8", "1234567", "10.1.2.3.4"):
        assert leaked not in out
    assert out.startswith("req <UUID> hex <HEX>")


def test_mask_sample_keeps_placeholders_and_short_values() -> None:
    out = mask_sample(
        "a@acme.example 203.0.113.9 code E1234 retry 3\nnext", Redactor("SUP-1", b"k")
    )
    assert out is not None
    assert "<HEX>" not in out
    assert out.count("<EMAIL_") == 1
    assert out.count("<IP_") == 1
    assert "code E1234 retry 3 | next" in out


def test_mask_sample_is_bounded() -> None:
    out = mask_sample("word " * 1000, Redactor("SUP-1", b"k"))
    assert out is not None
    assert len(out) <= MAX_SAMPLE


def test_mask_sample_drops_on_redaction_error(monkeypatch: pytest.MonkeyPatch) -> None:
    r = Redactor("SUP-1", b"k")

    def boom(text: str) -> str:
        raise RedactionError("nope")

    monkeypatch.setattr(r, "redact", boom)
    assert mask_sample("anything", r) is None


@settings(max_examples=300, deadline=None)
@given(log_lines_with_sensitive())
def test_template_never_leaks(case: tuple[str, list[str]]) -> None:
    line, sensitive = case
    template = template_of(line)
    sample = mask_sample(line, Redactor("K-1", b"k")) or ""
    for chunk in sensitive:
        assert chunk.casefold() not in template.casefold()
        assert chunk.casefold() not in sample.casefold()
    assert not find_matches(template)
    assert not find_matches(sample)


def _both(message: str) -> list[str]:
    return [template_of(message), mask_sample(message, Redactor("SUP-1", b"k")) or ""]


def test_f1_ipv6_masked_in_samples_and_after_key() -> None:
    sample = mask_sample("peer 2001:db8::1 reset", Redactor("SUP-1", b"k")) or ""
    assert "2001:db8" not in sample
    assert template_of("client ip:2001:db8:cafe:beef::1 refused") == "client ip:<IP> refused"
    out = mask_sample("client ip:2001:db8:cafe:beef::1 refused", Redactor("SUP-1", b"k")) or ""
    assert "cafe:beef" not in out


@pytest.mark.parametrize(
    "message", ["from node.203.0.113.10 refused", "peer ...203.0.113.10 reset"]
)
def test_f2_dot_prefixed_ipv4(message: str) -> None:
    for out in _both(message):
        assert "203.0.113.10" not in out
        assert "113" not in out


def test_f3_digit_groups_joined_by_dashes() -> None:
    message = "ssn 123-45-6789 order 81234-5678 acct 1234_5678_9012 card 1234-5678-9012-3456"
    for out in _both(message):
        for digits in ("6789", "5678", "9012", "3456", "123-45"):
            assert digits not in out
    for out in _both("user 1234567-89"):
        assert "1234567" not in out
    assert template_of("order 81234-5678") == template_of("order 99999-1234")


def test_f4_url_encoded_email() -> None:
    for out in _both("GET /v1/customers?email=jane%40acme.example 500"):
        assert "jane" not in out
        assert "acme.example" not in out
    for out in _both("GET email=jane%40acme.example"):
        assert "jane" not in out


def test_f5_placeholder_spoofing() -> None:
    for out in _both("auth <aBcDeFgHiJkLmNoPqRsT> rejected"):
        assert "aBcDeFgHiJkLmNoPqRsT" not in out
    spoof = "a" * 34
    for out in _both(f"auth <{spoof}> rejected"):
        assert spoof not in out


@pytest.mark.parametrize("secret", ["hunter2", "s3cr3tpw", "p4ss"])
def test_f6_credentials_in_non_http_urls(secret: str) -> None:
    messages = [
        f"db postgres://app:{secret}@db.acme.example:5432/orders",
        f"cache redis://:{secret}@cache.acme.example:6379",
        f"db mongodb+srv://u:{secret}@cluster.acme.example/db",
    ]
    for message in messages:
        assert template_of(message).endswith("<URL>")
        for out in _both(message):
            assert secret not in out


def test_f7a_base64_tokens() -> None:
    token = "Zm9vQmFy/YmF6+cXV4MTIzNDU2Nzg5MA=="
    for out in _both(f"saw {token} in header"):
        assert "Zm9v" not in out
        assert "MA==" not in out
    assert template_of(f"saw {token} in header") == "saw <TOKEN> in header"


def test_f7b_secret_keys() -> None:
    # R18(c) / final review I2: an unquoted value runs to the end of the line
    assert template_of("login password=hunter2 failed") == "login password=<SECRET>"
    assert template_of("api_key: zzzzzzzz bad") == "api_key: <SECRET>"
    assert template_of("token expired for order") == "token expired for order"
    assert template_of("auth failed token sk-abcdefghijklmnop") == "auth failed token <SECRET>"
    for out in _both("Authorization: Bearer abc.def-ghi"):
        assert "abc" not in out
        assert "def" not in out
    for out in _both("got Bearer abc.def-ghi here"):
        assert "abc" not in out
    for out in _both("Cookie: sid=zzzz1; theme=qqqq2"):
        assert "zzzz1" not in out
        assert "qqqq2" not in out
    for out in _both("access_token=qwertyuiop"):
        assert "qwertyuiop" not in out
    for out in _both('{"password": "hunter2"}'):
        assert "hunter2" not in out


def test_f8_card_straddling_the_sample_cut() -> None:
    card = "4111 1111 1111 1111"
    message = "x" * 494 + " " + card + " tail"
    out = mask_sample(message, Redactor("SUP-1", b"k")) or ""
    assert "4111" not in out
    assert "1111" not in out
    assert len(out) <= MAX_SAMPLE


def test_f9_control_characters_do_not_split_values() -> None:
    message = "user buyer1\x00@acme.example and \x1b[31mred\x1b[0m x\x07y"
    for out in _both(message):
        assert "buyer1" not in out
        assert "acme.example" not in out
    assert template_of("a\x1b[31mred\x1b[0m b\tc") == "ared b c"


@pytest.mark.parametrize(
    "message",
    [
        "ActiveRecord::RecordNotFound in OrdersController#show",
        "AbstractController::ActionNotFound",
        "std::runtime_error",
        "'std::bad_alloc'",
        "Vec::new failed",
        "WHERE id::text",
        "created_at::date",
    ],
)
def test_i1_scope_operators_are_not_ipv6(message: str) -> None:
    assert template_of(message) == message


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("peer 2001:db8::1 reset", "peer <IP> reset"),
        ("client ip:2001:db8:cafe:beef::1 refused", "client ip:<IP> refused"),
        ("addr fe80::1%eth0 up", "addr <IP>%<ID> up"),
        ("loopback ::1 ok", "loopback <IP> ok"),
        ("addr 64:ff9b::payment x", "addr <IP>payment x"),
        # accepted over-mask: four short hex groups look like an address (R12)
        ("12:34:56:789 seen", "<IP> seen"),
    ],
)
def test_i1_real_ipv6_still_masked(message: str, expected: str) -> None:
    assert template_of(message) == expected


@pytest.mark.parametrize(
    "message",
    [
        "dead::beef",
        "cafe::babe",
        "prefix 2001:db8:85a3:8a2e/64 assigned",
        "addr 2001:db8:85a3:0:0:8a2e:370 bad",
        "abcd:ef::bead",
    ],
)
def test_r12_hex_colon_runs_are_masked(message: str) -> None:
    for out in _both(message):
        assert "<IP" in out
        assert "beef" not in out
        assert "babe" not in out
        assert "2001" not in out
        assert "bead" not in out


@pytest.mark.parametrize(
    ("message", "template", "sample"),
    [
        ("ActiveRecord::RecordNotFound", None, None),
        (
            "ActiveRecord::RecordNotFound in OrdersController#show",
            None,
            None,
        ),
        ("AbstractController::ActionNotFound", None, None),
        ("std::runtime_error", None, None),
        ("std::bad_alloc", None, None),
        ("'std::bad_alloc'", None, None),
        ("Vec::new", None, None),
        ("Vec::new failed", None, None),
        ("id::text", None, None),
        ("WHERE id::text", None, None),
        ("created_at::date", None, None),
        ("Aws::S3::Errors::NoSuchKey", None, None),
        # spec L13 word rule: a word with a digit and a letter of length >= 4 is <ID> (R16)
        ("Mysql2::Error", "<ID>::Error", None),
        ("Win32::OLE", "<ID>::OLE", None),
        ("WHERE id = $1::uuid", "WHERE id = $<NUM>::uuid", None),
    ],
)
def test_r15_identifiers_keep_their_text(
    message: str, template: str | None, sample: str | None
) -> None:
    """Glued scope operators are not addresses; only the spec's word markers apply (R15)."""
    assert template_of(message) == (template or message)
    assert mask_sample(message, Redactor("SUP-1", b"k")) == (sample or message)


@pytest.mark.parametrize(
    ("message", "template", "sample"),
    [
        # Python logging's default format: two colon-joined words before the address
        ("ERROR:root:2001:db8::1 connection reset", "ERROR:root:<IP> connection reset", None),
        ("client:addr:2001:db8::1", "client:addr:<IP>", None),
        ("src:ip:fe80::1:2:3", "src:ip:<IP>", None),
        ("Foo::Bar::2001:db8::1", "Foo::Bar<IP>", None),
        # eight groups, six of them of two digits: not a MAC inside an address
        ("peer 2001:db8:7f:1a:50:39:be:f0 reset", "peer <IP> reset", None),
        ("2001:7f:1a:50:39:be:f0:1", "<IP>", None),
        ("dead::beef", "<IP>", None),
        ("cafe::babe", "<IP>", None),
        (
            "prefix 2001:db8:85a3:8a2e/64 assigned",
            "prefix <IP>/<NUM> assigned",
            "prefix <IP>/64 assigned",
        ),
        ("addr 2001:db8:85a3:0:0:8a2e:370 bad", "addr <IP> bad", None),
        ("abcd:ef::bead", "<IP>", None),
        ("peer 2001:db8::1 reset", "peer <IP> reset", None),
        ("client ip:2001:db8:cafe:beef::1 refused", "client ip:<IP> refused", None),
        ("::1", "<IP>", None),
        ("[::1]:5432", "[<IP>]:<NUM>", "[<IP>]:5432"),
        (
            "WARNING:root:fe80::1ff:fe23:4567:890a unreachable",
            "WARNING:root:<IP> unreachable",
            None,
        ),
        ("listening on [::]:8080", "listening on [<IP>]:<NUM>", "listening on [<IP>]:8080"),
    ],
)
def test_r15_hex_runs_become_ip(message: str, template: str, sample: str | None) -> None:
    assert template_of(message) == template
    assert mask_sample(message, Redactor("SUP-1", b"k")) == (sample or template)


def test_r15_mac_runs() -> None:
    assert template_of("nic 00:1a:2b:3c:4d:5e down") == "nic <MAC> down"
    assert mask_sample("nic 00:1a:2b:3c:4d:5e down", Redactor("SUP-1", b"k")) == "nic <MAC> down"
    for message in ("mac:00:1a:2b:3c:4d:5e", "failed:00:1a:2b:3c:4d:5e"):
        for out in _both(message):
            assert out
            assert "5e" not in out
            assert "00:1a" not in out


def test_r12_plain_times_keep_their_output() -> None:
    assert template_of("at 12:34:56 ok") == "at <TS> ok"
    assert template_of("created_at:2001:db8::1 x") == "created_at:<IP> x"


@pytest.mark.parametrize(
    "message",
    ["user buyer1\r@acme.example", "user buyer1\n@acme.example", "user buyer1\u2028@acme.example"],
)
def test_n1_value_split_across_lines_is_not_sampled(message: str) -> None:
    out = mask_sample(message, Redactor("SUP-1", b"k"))
    assert out is None or "buyer1" not in out


@pytest.mark.parametrize("sep", ["\r", "\n", "\u2029"])
def test_n1_card_split_across_lines_is_not_sampled(sep: str) -> None:
    out = mask_sample(f"card 4111 1111{sep}1111 1111 end", Redactor("SUP-1", b"k"))
    assert out is None or "4111" not in out


def test_n1_split_value_checked_before_the_sample_cap() -> None:
    # The 500-char cap must not cut the domain off before the split-value check runs.
    for padding in range(440, 520):
        message = "w " * (padding // 2) + "login failed for john.smith\r@acme.example tail"
        out = mask_sample(message, Redactor("SUP-1", b"k"))
        assert out is None or "john.smith" not in out, padding


@pytest.mark.parametrize(
    "message",
    [
        "login failed for john.smith\r@acme.example",
        "login failed for john.smith\n@acme.example",
        "login failed for john.smith \r\n @acme.example",
        "login failed for john.smith\u2028@acme.example",
        "login failed for john.smith\n\n@acme.example",
        "card 4111 1111\n1111 1111 end",
        "call +1 415\n555 0132",
        "from 10.1\n.2.3 refused",
        "peer 2001:db8:\n:1 reset",
        "peer 2001:db8:85a3\n::1 reset",
    ],
)
def test_template_value_split_across_lines_is_unparseable(message: str) -> None:
    assert template_of(message) == UNPARSEABLE


@pytest.mark.parametrize("message", ["peer 2001:db8:\n:1 reset", "peer 2001:db8:85a3\n::1 reset"])
def test_ipv6_split_across_lines_is_not_sampled(message: str) -> None:
    assert mask_sample(message, Redactor("SUP-1", b"k")) is None


@pytest.mark.parametrize(
    "message",
    [
        "login failed for john.smith\r@acme.example",
        # R17: "john" is an uncovered line-1 part of the email crossing the break
        "user john\r.smith@acme.example",
    ],
)
def test_r17_uncovered_head_of_a_split_value_drops_both(message: str) -> None:
    assert template_of(message) == UNPARSEABLE
    assert mask_sample(message, Redactor("SUP-1", b"k")) is None


_PANIC = "thread 'main' panicked at src/main.rs:4:5:"


@pytest.mark.parametrize(
    "next_line",
    [
        "called `Option::unwrap()` on a `None` value",
        "assertion `left == right` failed",
        "explicit panic",
        "attempt to subtract with overflow",
        "index out of bounds: the len is 3 but the index is 5",
        "called `Result::unwrap()` on an `Err` value: Os { code: 2 }",
    ],
)
def test_r17_rust_panic_template_does_not_depend_on_next_line(next_line: str) -> None:
    message = f"{_PANIC}\n{next_line}"
    assert template_of(message) == template_of(_PANIC) != UNPARSEABLE
    # R18(a): line 1 ends in "src/main.rs:<IP>", so the sample is dropped (accepted over-drop)
    assert mask_sample(message, Redactor("SUP-1", b"k")) is None


def test_r18_rust_backtrace_frames_are_not_sampled() -> None:
    # R18(b): "597:5" + "1: core" join into a 3-colon run across the break; samples count any
    # such run, so the sample is dropped (accepted over-drop: samples are opt-in).
    message = (
        "stack backtrace:\n   0: rust_begin_unwind\n"
        "             at /rustc/90c541806f23a127002de5b4038be731ba1458ca/library/std/src/"
        "panicking.rs:597:5\n   1: core::panicking::panic_fmt\n"
        "             at /rustc/90c541806f23a127002de5b4038be731ba1458ca/library/core/src/"
        "panicking.rs:72:14"
    )
    assert mask_sample(message, Redactor("SUP-1", b"k")) is None


@pytest.mark.parametrize(
    ("message", "template", "hidden"),
    [
        # N1: "" joins make an address-like run out of a covered or time-like line end
        ("Job finished at 10:00:00\n12:00:00 next run", "Job finished at <TS>", None),
        ("peer 2001:db8::1\nabort: reset", "peer <IP>", "2001"),
        # N2: a value ending line 1 is extended by a continuation line starting with a word
        (
            "Failed to charge customer bob@acme.example\nTraceback (most recent call last):",
            "Failed to charge customer <EMAIL>",
            "bob@",
        ),
        (
            "BadCredentialsException: Bad credentials for bob@acme.example\n"
            "\tat org.Foo.bar(Foo.java:1)",
            "BadCredentialsException: Bad credentials for <EMAIL>",
            "bob@",
        ),
        (
            "Invalid key sk-abcdefghijklmnop\n\tat org.Foo.bar(Foo.java:1)",
            "Invalid key <SECRET>",
            "sk-",
        ),
        ("SMS to +1 415 555 0132\n2 retries", "SMS to <PHONE>", "415"),
        (
            "connection refused from 10.0.0.1\n2 retries left",
            "connection refused from <IP>",
            "10.0",
        ),
    ],
)
def test_r17_covered_line_end_is_not_a_split_value(
    message: str, template: str, hidden: str | None
) -> None:
    assert template_of(message) == template
    if hidden:
        assert hidden not in template
    # R18: samples are stricter. A masked value at a line end (or, for the times, a 4-colon
    # run across the break) drops the sample, since the next line may hold the value's rest.
    assert mask_sample(message, Redactor("SUP-1", b"k")) is None


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("line one\nline two", "line one"),
        ("error: boom\nTraceback (most recent call last):", "error: boom"),
        ("order 12345\n67890 items failed", "order <NUM>"),
    ],
)
def test_template_ordinary_next_line_is_ignored(message: str, expected: str) -> None:
    assert template_of(message) == expected


def test_value_split_at_the_window_cut() -> None:
    # The 1000-char window may end exactly at the line break inside a split value; the
    # second half is then never seen, so the half before the break must not be shown.
    for padding in range(930, 985):
        message = (
            "https://s3.example/b/o?X-Sig="
            + "a" * padding
            + " login failed for john.smith\r@acme.example tail"
        )
        for out in _both(message):
            assert "john.smith" not in out, padding


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        # R15: the hex run takes in the key's trailing hex letters, so it is not a plain MAC
        ("mac:", "m<IP> down"),
        ("failed:", "fail<IP> down"),
        ("mac-", "mac-<MAC> down"),
        ("failed00", "fail<IP> down"),
        ("hw:", "hw:<IP> down"),
    ],
)
def test_i2_mac_after_hex_word(prefix: str, expected: str) -> None:
    for out in _both(f"{prefix}00:1a:2b:3c:4d:5e down"):
        assert out == expected
    # the whole hex run is masked, so the template does not depend on the MAC's last octet
    assert template_of("mac:00:1a:2b:3c:4d:5e down") == template_of("mac:ff:ee:dd:cc:bb:aa down")


@pytest.mark.parametrize(
    ("number", "needle"), [("4111 1111 1111 1111", "1111"), ("+1 415 555 0132", "415")]
)
def test_i3_number_split_by_window_cut(number: str, needle: str) -> None:
    # Sweep the padding so that, for some k, the 1000-char cut falls inside the number.
    for padding in range(930, 985):
        message = "https://s3.example/b/o?X-Sig=" + "a" * padding + f" {number} tail"
        for out in _both(message):
            assert needle not in out, padding


def test_m1_carriage_return_is_a_line_break() -> None:
    assert template_of("first error\rsecond error") == "first error"
    assert template_of("first error\r\nsecond error") == "first error"
    out = mask_sample("first error\rsecond error", Redactor("SUP-1", b"k"))
    assert out == "first error | second error"


def test_f10_mac_addresses() -> None:
    assert template_of("nic 00:1a:2b:3c:4d:5e down") == "nic <MAC> down"
    assert template_of("nic 00-1A-2B-3C-4D-5E down") == "nic <MAC> down"
    out = mask_sample("nic 00:1a:2b:3c:4d:5e down", Redactor("SUP-1", b"k")) or ""
    assert "2b:3c" not in out


# Final review I2 / ruling R18(c): one credential rule for templates and samples. The whole
# value is masked: a quoted value through its closing quote and anything glued to it, an
# unquoted value at least to the next whitespace and on to the end of the line, unless a
# `,` `;` `&` starts another `key=`/`key:` pair. `=>` is a separator; camelCase and compound
# keys count.
@pytest.mark.parametrize(
    ("message", "template", "hidden"),
    [
        (
            "login attempt password='my secret phrase' rejected",
            "login attempt password=<SECRET> rejected",
            ["my secret", "secret phrase", "phrase"],
        ),
        ("login password => 'hunter2' for x", "login password => <SECRET> for x", ["hunter2"]),
        ("login password => letmein", "login password => <SECRET>", ["letmein"]),
        ('{"accessToken":"qwertyuiopasdf"}', '{"accessToken":<SECRET>', ["qwertyuiopasdf"]),
        (
            "User{name=bob, userPassword=letmein}",
            "User{name=bob, userPassword=<SECRET>",
            ["letmein"],
        ),
        ("api_key: 4111 1111 1111 1111", "api_key: <SECRET>", ["4111", "1111"]),
        (
            '{"user": "x", "password": "hunter two words", "ok": true}',
            '{"user": "x", "password": <SECRET>, "ok": true}',
            ["hunter", "two words"],
        ),
        (
            "db connect failed: password = open sesame please",
            "db connect failed: password = <SECRET>",
            ["open", "sesame", "please"],
        ),
        (
            'login {"password": "ab\\"cd ef", "ok": 1}',
            'login {"password": <SECRET>, "ok": <NUM>}',
            ["ab", "cd ef"],
        ),
        ("token = abc def ghi; retry=3", "token = <SECRET>; retry=<NUM>", ["abc", "def", "ghi"]),
        ("password: x&user=y", "password: <SECRET>", ["user"]),
        # controller ruling on the security review of the I2 regex: a `,` `;` `&` inside a
        # secret does not end it; only a delimiter that starts another pair does
        ("password=abc,def ok", "password=<SECRET>", ["abc", "def"]),
        ("password=x, user=bob", "password=<SECRET> user=bob", ["x,"]),
        ('password="p,w"tail', "password=<SECRET>", ["p,w", "tail"]),
        ('password="p,w"tail, user=bob', "password=<SECRET>, user=bob", ["p,w", "tail"]),
        ("password=,abc def", "password=<SECRET>", ["abc", "def"]),
        ("password=p&ss ok; retry=3", "password=<SECRET>; retry=<NUM>", ["p&ss", "ss ok"]),
        ("token=a, b;c=d", "token=<SECRET>;c=d", ["a, b"]),
    ],
)
def test_i2_credential_value_is_masked_whole(
    message: str, template: str, hidden: list[str]
) -> None:
    assert template_of(message) == template
    sample = mask_sample(message, Redactor("SUP-1", b"k"))
    assert sample is not None
    for needle in hidden:
        assert needle not in sample
    assert "<SECRET>" in sample


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("token=a;b&c", "token=<SECRET>"),
        ("password=abc,def ok", "password=<SECRET>"),
        ("password=x, user=bob", "password=<SECRET> user=bob"),
        ('password="p,w"tail', "password=<SECRET>"),
        ('{"password": "a,b"x, "ok": "y"}', '{"password": <SECRET>, "ok": "y"}'),
    ],
)
def test_i2_delimiters_inside_a_secret_do_not_end_it(message: str, expected: str) -> None:
    assert template_of(message) == expected
    assert mask_sample(message, Redactor("SUP-1", b"k")) == expected


@pytest.mark.parametrize(
    "key",
    [
        "accessToken",
        "userPassword",
        "sessionToken",
        "clientSecret",
        "apiKey",
        "authToken",
        "privateKey",
        "ACCESS_KEY",
        "x-api-key",
        "passwordHash",
        "token_value",
        "sessionCookie",
        "proxyAuthorization",
    ],
)
@pytest.mark.parametrize("separator", ["=", ": ", " => ", '":"'])
def test_i2_compound_and_camel_case_keys(key: str, separator: str) -> None:
    for out in _both(f"auth {key}{separator}letmein ok"):
        assert "letmein" not in out
        assert "<SECRET>" in out


def test_i2_secret_word_without_a_separator_is_left_alone() -> None:
    assert template_of("token expired for order") == "token expired for order"
    assert template_of("password reset requested") == "password reset requested"


# Ruling R18(a): a masked value ending a line, followed by another line, may continue there
# ("tok sk-abcdefgh\rijklmnopqrst"); the sample is dropped. Templates read line 1 only.
@pytest.mark.parametrize(
    ("message", "template"),
    [
        ("user 2001:db8:85a3:0:0\n8a2e:0370:7334 failed", "user <IP>"),
        ("user 2001:db8:85a3:0:0:8a2e\n0370:7334", "user <IP>"),
        ("mac 3c:4d:5e:6f:7a:8b:9c\n3c:4d:5e", "mac <IP>"),
        ("tok sk-abcdefgh\rijklmnopqrst", "tok <SECRET>"),
        ("password=abc\rdef", "password=<SECRET>"),
        ("from 203.0.113.5\n7 rest", "from <IP>"),
        ("to bob@acme.example\n.org rest", "to <EMAIL>"),
        ("order 812411\n99 items", "order <NUM>"),
    ],
)
def test_r18a_masked_value_at_a_line_end_drops_the_sample(message: str, template: str) -> None:
    assert template_of(message) == template
    assert mask_sample(message, Redactor("SUP-1", b"k")) is None


def test_r18a_unmasked_line_end_keeps_the_sample() -> None:
    out = mask_sample("first error\rsecond error", Redactor("SUP-1", b"k"))
    assert out == "first error | second error"
    out = mask_sample("charge failed for <EMAIL_abcdef> hmm\nretry", Redactor("SUP-1", b"k"))
    assert out is not None


# Ruling R18(b): in samples any address-like run that a line break splits counts, whatever its
# colon count. Templates keep the whole-address shape rule.
@pytest.mark.parametrize(
    ("message", "template"),
    [
        ("peer 2001:db8:\n85a3:8a2e down", "peer <NUM>:db8:"),
        ("peer 2001:db8:85a3\n:8a2e:1 down", "peer <NUM>:db8:<ID>"),
        ("peer 2001:db8\n:85a3:8a2e down", "peer <NUM>:db8"),
    ],
)
def test_r18b_short_address_split_across_lines_drops_the_sample(
    message: str, template: str
) -> None:
    assert template_of(message) == template
    assert mask_sample(message, Redactor("SUP-1", b"k")) is None


# Escaped-JSON credentials (logs hand-over, section 4.1): a key written with escaped quotes,
# as in JSON inside a JSON string, is still a credential key, so its value is masked.
@pytest.mark.parametrize(
    "message",
    [
        '\\"password\\":\\"letmein\\"',
        'request body={\\"user\\":\\"bob\\",\\"password\\":\\"letmein\\"} rejected',
        '{"payload": "{\\"password\\":\\"letmein\\"}", "ok": true}',
        '{"payload": "{\\\\\\"password\\\\\\": \\\\\\"letmein\\\\\\"}"}',
    ],
)
def test_escaped_json_credential_is_masked(message: str) -> None:
    template = template_of(message)
    assert "letmein" not in template
    assert "<SECRET>" in template
    sample = mask_sample(message, Redactor("SUP-1", b"k"))
    assert sample is not None
    assert "letmein" not in sample
    assert "<SECRET>" in sample
