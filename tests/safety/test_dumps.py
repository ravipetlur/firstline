"""Byte dumps in test output: each dump-shaped run is held back before the model sees it."""

from __future__ import annotations

import base64
import pprint
import random
import time
from array import array
from collections.abc import Callable

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from firstline.safety.dumps import (
    BYTE_LIST_MIN,
    DUMP_MIN_BYTES,
    ESCAPE_MIN,
    RAW_MIN,
    WITHHELD,
    withheld_note,
    withhold_dumps,
)

DATA = random.Random(7).randbytes(64)
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + random.Random(11).randbytes(48)
BLOBS = pytest.mark.parametrize("data", [DATA, PNG], ids=["random", "png"])

PRE = (
    "============================= test session starts ==============================\n"
    "collected 3 items\n"
    "\n"
    "tests/test_logo.py F\n"
    "\n"
    "----------------------------- Captured stdout call -----------------------------"
)
POST = (
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_logo.py::test_logo_bytes - AssertionError\n"
    "1 failed in 0.12s"
)


def wrap(dump: str) -> str:
    return f"{PRE}\n{dump}\n{POST}"


def leftovers(printed: str, result: str, n: int) -> list[str]:
    """Every `n`-character slice of `printed` still found in `result`."""
    return [printed[i : i + n] for i in range(len(printed) - n + 1) if printed[i : i + n] in result]


def column(chunk: bytes) -> str:
    return "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)


def xxd(data: bytes) -> str:
    rows = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        groups = " ".join(chunk[i : i + 2].hex() for i in range(0, len(chunk), 2))
        rows.append(f"{off:08x}: {groups:<39}  {column(chunk)}")
    return "\n".join(rows)


def hexdump_c(data: bytes) -> str:
    rows = []
    for off in range(0, len(data), 16):
        chunk = data[off : off + 16]
        left = " ".join(f"{b:02x}" for b in chunk[:8])
        right = " ".join(f"{b:02x}" for b in chunk[8:])
        rows.append(f"{off:08x}  {left:<23}  {right:<23}  |{column(chunk)}|")
    rows.append(f"{len(data):08x}")
    return "\n".join(rows)


def raw(data: bytes) -> str:
    """As the container runner decodes test output."""
    return data.decode("utf-8", errors="replace").replace("\x00", "\ufffd")


def hex_lines(data: bytes) -> str:
    return "\n".join(data[i : i + 16].hex() for i in range(0, len(data), 16))


def numpy_like(data: bytes) -> str:
    items = [f"{b:3d}" for b in data]
    rows = [" ".join(items[i : i + 18]) for i in range(0, len(items), 18)]
    return "[" + "\n ".join(rows) + "]"


def test_constants() -> None:
    assert WITHHELD == "[withheld: byte dump]"
    assert (DUMP_MIN_BYTES, ESCAPE_MIN, BYTE_LIST_MIN, RAW_MIN) == (33, 16, 16, 8)


# -- each shape ---------------------------------------------------------------------------------


HEX_FORMS: dict[str, Callable[[bytes], str]] = {
    "bare": bytes.hex,
    "spaced pairs": lambda d: " ".join(f"{b:02x}" for b in d),
    "colons": lambda d: d.hex(":"),
    "commas": lambda d: ", ".join(f"0x{b:02x}" for b in d),
    "upper": lambda d: d.hex().upper(),
    "xxd": xxd,
    "hexdump -C": hexdump_c,
}


@BLOBS
@pytest.mark.parametrize("form", sorted(HEX_FORMS))
def test_hex_dump_withheld(data: bytes, form: str) -> None:
    dump = HEX_FORMS[form](data)
    held, count = withhold_dumps(wrap(dump))
    assert count >= 1
    assert not leftovers(data.hex(), held, 16)
    assert not leftovers(dump, held, 16)
    assert held.startswith(PRE + "\n") and held.endswith("\n" + POST)


def test_xxd_and_hexdump_lines_are_held_back_whole() -> None:
    for dump in (xxd(PNG), hexdump_c(PNG)):
        assert withhold_dumps(wrap(dump)) == (wrap(WITHHELD), 1)


@BLOBS
@pytest.mark.parametrize(
    "encode",
    [base64.b64encode, base64.urlsafe_b64encode, base64.encodebytes],
    ids=["standard", "url-safe", "wrapped"],
)
def test_base64_dump_withheld(data: bytes, encode: Callable[[bytes], bytes]) -> None:
    dump = encode(data).decode()
    held, count = withhold_dumps(wrap(dump))
    assert count >= 1
    assert not leftovers(dump, held, 16)


def test_wrapped_base64_withheld_as_one_run() -> None:
    dump = base64.encodebytes(bytes(range(256)) * 2).decode()  # wrapped at 76 characters
    assert dump.count("\n") == 9
    held, count = withhold_dumps(wrap(dump.rstrip("\n")))
    assert (held, count) == (wrap(WITHHELD), 1)


@BLOBS
def test_byte_escape_repr_withheld(data: bytes) -> None:
    for printed, dump in (
        (repr(data), repr(data)),
        (repr(bytearray(data)), repr(bytearray(data))),
        (repr(data), f"E       AssertionError: assert {data!r} == b''"),
        (pprint.pformat(data, width=60), pprint.pformat(data, width=60)),
    ):
        held, count = withhold_dumps(wrap(dump))
        assert count >= 1, dump
        assert not leftovers(printed, held, 16), dump


def test_escape_in_an_assertion_line_keeps_the_line() -> None:
    q = repr(PNG)[1]  # the quote repr picked
    line = f"E       AssertionError: assert {PNG!r} == b''"
    held, count = withhold_dumps(line)
    assert (held, count) == (f"E       AssertionError: assert b{q}{WITHHELD}{q} == b''", 1)


@BLOBS
def test_byte_list_withheld(data: bytes) -> None:
    for printed, dump in (
        (str(list(data)), str(list(data))),
        (str(list(bytearray(data))), str(list(bytearray(data)))),
        (repr(array("B", data)), repr(array("B", data))),
        (str(tuple(data)), str(tuple(data))),
        (str(list(data)), f"E       AssertionError: assert {list(data)} == []"),
        (numpy_like(data), numpy_like(data)),
        (pprint.pformat(list(data)), pprint.pformat(list(data))),
    ):
        held, count = withhold_dumps(wrap(dump))
        assert count >= 1, dump
        assert not leftovers(printed, held, 16), dump


@BLOBS
def test_raw_bytes_withheld(data: bytes) -> None:
    dump = raw(data)
    held, count = withhold_dumps(wrap(dump))
    assert count >= 1
    assert not leftovers(dump, held, 16)
    assert held.startswith(PRE + "\n") and held.endswith("\n" + POST)


@pytest.mark.parametrize(
    "form", [hex_lines, xxd, hexdump_c], ids=["bare lines", "xxd", "hexdump -C"]
)
def test_multiline_dump_withheld_as_one_run(form: Callable[[bytes], str]) -> None:
    data = random.Random(9).randbytes(512)
    dump = form(data)
    assert dump.count("\n") >= 31  # 16 bytes per line
    assert withhold_dumps(wrap(dump)) == (wrap(WITHHELD), 1)


def test_separate_dumps_count_separately() -> None:
    text = f"first\n{DATA.hex()}\nbetween\n{base64.b64encode(PNG).decode()}\nlast"
    assert withhold_dumps(text) == (f"first\n{WITHHELD}\nbetween\n{WITHHELD}\nlast", 2)


# -- thresholds ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("small", "large"),
    [
        (DATA[:32].hex(), DATA[:33].hex()),
        (DATA[:32].hex(" "), DATA[:33].hex(" ")),
        (base64.b64encode(DATA[:32]).decode(), base64.b64encode(DATA[:33]).decode()),
        (repr(bytes(range(128, 143))), repr(bytes(range(128, 144)))),
        (str(list(range(100, 115))), str(list(range(100, 116)))),
        ("ok " + "\ufffd" * 7, "ok " + "\ufffd" * 8),
        (
            "ok " + "\x00\x01\x02\x03" + "\x7f\x85\x0c",
            "ok " + "\x00\x01\x02\x03" + "\x7f\x85\x0c\x1b",
        ),
    ],
    ids=["hex", "hex pairs", "base64", "escapes", "byte list", "replacement", "control"],
)
def test_thresholds(small: str, large: str) -> None:
    assert withhold_dumps(small) == (small, 0)
    assert withhold_dumps(large) == (WITHHELD, 1)


def test_lone_sha256_passes_but_a_longer_hex_run_does_not() -> None:
    sha256 = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    assert withhold_dumps(sha256) == (sha256, 0)
    assert withhold_dumps(sha256 + "ab") == (WITHHELD, 1)


# -- normal output ------------------------------------------------------------------------------

NORMAL = """\
============================= test session starts ==============================
platform linux -- Python 3.12.1, pytest-8.3.2, pluggy-1.5.0
rootdir: /app
configfile: pyproject.toml
plugins: cov-5.0.0, hypothesis-6.112.0
collected 14 items

tests/test_app.py ..F...........                                         [100%]

=================================== FAILURES ===================================
____________ test_run_tests_output_secret_never_reaches_provider _____________

    def test_run_tests_output_secret_never_reaches_provider():
        result = run_build(TICKET)
>       assert result.status == {"status": 503, "retries": [5, 20, 60], "ok": False}
E       AssertionError: assert 'failed' == {'ok': False, 'retries': [5, 20, 60], 'status': 503}
E        +  where 'failed' = Build(id='123e4567-e89b-12d3-a456-426614174000', status='failed')

src/acme/build.py:88: in run_build
    return _client.post(f"{BASE}/builds", json=payload)
/usr/local/lib/python3.12/site-packages/httpx/_client.py:1145: in post
    return self.request(
E   httpx.ConnectError: [Errno 111] Connection refused
<acme.retry.Policy object at 0x7f3a2b1c4d50>
----------------------------- Captured stdout call -----------------------------
HEAD is now at 3f2a9c4e1b7d8a6f5e4d3c2b1a0f9e8d7c6b5a49 Fix the retry counter
sha256 of the bundle:
9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
image: registry.example.com/acme-api@sha256:\
4d3c2b1a0f9e8d7c6b5a493f2a9c4e1b7d8a6f5e4d3c2b1a0f9e8d7c6b5a49
Fetching https://acme.example/api/v1/tickets/SUP-1234/attachments?page=2&per_page=50
Reading /app/packages/acme_billing/src/acme_billing/connectors/invoice_service/retry_policy.py
Retrying in 5s (attempt 2 of 3): {'url': 'https://acme.example/hooks', 'status': 503}
=========================== short test summary info ============================
FAILED tests/test_app.py::test_run_tests_output_secret_never_reaches_provider - AssertionError: \
assert 'failed' == {'ok': False, 'retries': [5, 20, 60], 'status': 503}
FAILED tests/test_invoices.py::test_rejects_invoice_when_customer_has_outstanding_balance_and\
_the_grace_period_has_expired
--- FAIL: TestInvoiceService_RejectsInvoiceWhenCustomerHasOutstandingBalance (0.01s)
    at com.acme.billing.InvoiceServiceTest.shouldRejectInvoiceWhenCustomerHasOutstandingBalance\
(InvoiceServiceTest.java:42)
Name                                   Stmts   Miss  Cover   Missing
--------------------------------------------------------------------
src/acme/retry.py                        120     30    75%   12, 15, 19, 23, 27, 31, 35, 39, \
43, 47, 51, 55, 59, 63, 67, 71, 75
1 failed, 13 passed in 0.52s
"""


def test_normal_output_unchanged() -> None:
    assert withhold_dumps(NORMAL) == (NORMAL, 0)


def test_crlf_output_unchanged() -> None:
    text = NORMAL.replace("\n", "\r\n")
    assert withhold_dumps(text) == (text, 0)


def test_ansi_colours_are_not_raw_bytes() -> None:
    red, green, bold, reset = "\x1b[31m", "\x1b[32m", "\x1b[1m", "\x1b[0m"
    summary = (
        f"{red}{bold}===== {red}1 failed{reset}, {green}13 passed{reset}{red} "
        f"in 0.52s{reset}{red} ====={reset}"
    )
    assert summary.count("\x1b") >= RAW_MIN
    text = f"{summary}\n{red}FAILED{reset} tests/test_app.py::test_retry"
    assert withhold_dumps(text) == (text, 0)


def test_colour_codes_in_a_repr_are_not_byte_escapes() -> None:
    coloured = repr("\x1b[31mFAILED\x1b[0m \x1b[1mtest_retry\x1b[0m " * 6)
    assert coloured.count("\\x1b") >= ESCAPE_MIN
    assert withhold_dumps(coloured) == (coloured, 0)


def test_empty_text() -> None:
    assert withhold_dumps("") == ("", 0)


# -- the property -------------------------------------------------------------------------------

SHAPES: dict[str, Callable[[bytes], str]] = {
    **{f"hex {name}": form for name, form in HEX_FORMS.items()},
    "base64": lambda d: base64.b64encode(d).decode(),
    "base64 url-safe": lambda d: base64.urlsafe_b64encode(d).decode(),
    "base64 wrapped": lambda d: base64.encodebytes(d).decode(),
    "bytes repr": repr,
    "byte list": lambda d: str(list(d)),
    "raw": raw,
}


@settings(max_examples=300, derandomize=True, deadline=None)
@given(
    seed=st.integers(0, 2**32 - 1),
    size=st.integers(48, 1024),
    shape=st.sampled_from(sorted(SHAPES)),
    inline=st.booleans(),
)
def test_hold_back_property(seed: int, size: int, shape: str, inline: bool) -> None:
    data = random.Random(seed).randbytes(size)
    printed = SHAPES[shape](data)
    dump = printed
    if inline and "\n" not in printed:
        dump = f"E       AssertionError: assert {printed} == b''"
    held, count = withhold_dumps(wrap(dump))
    assert count >= 1
    assert not leftovers(printed, held, 64)


# -- the note -----------------------------------------------------------------------------------


def test_withheld_note_wording() -> None:
    assert withheld_note(1) == (
        "[1 byte dump withheld: Firstline does not show binary file content to the model]"
    )
    assert withheld_note(3) == (
        "[3 byte dumps withheld: Firstline does not show binary file content to the model]"
    )


# -- cost ---------------------------------------------------------------------------------------

ADVERSARIAL = [
    "a" * 20_000,
    "A" * 19_999 + "a",
    "Ab" * 10_000,
    "0" * 20_000,
    "0 " * 10_000,
    "0x" * 10_000,
    "00:" * 6_666,
    "1, " * 6_666,
    "[1, " * 5_000,
    "\\x0" * 6_666,
    "\\x00" * 5_000,
    "\\x00" + "a" * 16 + "\\x00" * 4_990,
    "'" * 20_000,
    "\ufffd" * 20_000,
    "\x1b[" * 10_000,
    "\x1b[0;" * 5_000,
    " " * 19_999 + "x",
    "00000000: " + "0" * 19_990,
    "00000000  " + "00 " * 6_660,
    ("00000000: 8950 4e47 0d0a 1a0a 0000 000d 4948 4452  .PNG........IHDR\n" * 300)[:20_000],
    "ab" * 10_000,
    "+/" * 10_000,
    "_-" * 10_000,
    ("x" * 199 + "\n") * 100,
    "\n" * 20_000,
]


@pytest.mark.parametrize("text", ADVERSARIAL, ids=range(len(ADVERSARIAL)))
def test_withhold_dumps_is_linear_on_adversarial_tails(text: str) -> None:
    assert len(text) <= 20_000
    start = time.perf_counter()
    withhold_dumps(text)
    assert time.perf_counter() - start < 1.0
