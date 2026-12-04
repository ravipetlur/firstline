"""Byte dumps in test output: each dump-shaped run is held back before the model sees it."""

from __future__ import annotations

import base64
import hashlib
import pprint
import random
import re
import time
import unicodedata
import uuid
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
from firstline.safety.redact import Redactor, normalize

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


# -- dashes, prefixes, labels, UUIDs and normal form ---------------------------------------------

BIG = random.Random(7).randbytes(256)
KB = random.Random(7).randbytes(1024)


def rebuilt(data: bytes, held: str) -> int:
    """8-byte windows of `data` a reader could rebuild from the hex digits left in `held`,
    once the redactor has put it in its normal form."""
    h, flat = data.hex(), re.sub(r"[^0-9a-f]", "", normalize(held).lower())
    return sum(1 for i in range(0, len(h) - 15, 16) if h[i : i + 16] in flat)


@pytest.mark.parametrize(
    "form",
    [
        lambda d: d.hex("-"),
        lambda d: "Actual: " + d.hex("-").upper(),
        lambda d: " \\x" + d.hex(),
        lambda d: 'Expected "\\\\x' + d.hex() + '" to equal ""',
    ],
    ids=["bytes.hex('-')", ".NET BitConverter", "PostgreSQL bytea", "bytea in an assertion"],
)
def test_dashed_and_prefixed_hex_withheld(form: Callable[[bytes], str]) -> None:
    held, count = withhold_dumps(wrap(form(BIG)))
    assert count >= 1
    assert rebuilt(BIG, held) == 0
    assert held.startswith(PRE + "\n") and held.endswith("\n" + POST)


def test_a_label_before_a_dump_on_its_line_is_kept() -> None:
    line = "Actual: " + BIG.hex("-").upper()
    assert withhold_dumps(line) == (f"Actual: {WITHHELD}", 1)


@pytest.mark.parametrize(
    "form",
    [lambda d: d.hex("-", 2), lambda d: d.hex("-", 4).upper(), lambda d: "got " + d.hex("-", 2)],
    ids=["2-byte groups", "4-byte groups", "labelled"],
)
def test_dash_groups_of_one_width_withheld(form: Callable[[bytes], str]) -> None:
    held, count = withhold_dumps(wrap(form(BIG)))
    assert count >= 1
    assert rebuilt(BIG, held) == 0


def test_colon_and_space_pairs_withheld() -> None:
    # The probe: `07: 08: 09: ...`, over 100 bytes, passed whole.
    probe = ": ".join(f"{b:02x}" for b in range(7, 120))
    held, count = withhold_dumps(wrap(probe))
    assert count >= 1 and probe[:24] not in held
    assert held.startswith(PRE + "\n") and held.endswith("\n" + POST)


@pytest.mark.parametrize("sep", [": ", " : ", " :", ":\t"], ids=repr)
def test_spaced_colon_separators_withheld(sep: str) -> None:
    for data in (PNG, BIG):  # `89: 50: 4e: 47...`
        dump = sep.join(f"{b:02x}" for b in data)
        held, count = withhold_dumps(wrap(dump))
        assert count >= 1, sep
        assert rebuilt(data, held) == 0, sep
        assert not leftovers(dump, held, 16), sep


def test_a_label_number_before_one_colon_stays_with_its_label() -> None:
    # One `: ` after a label's number never joins it to the dump: labels stay whole.
    for label in ("row 3: ", "row 12: ", "chunk 0a: "):
        assert withhold_dumps(label + BIG.hex()) == (label + WITHHELD, 1), label
        spaced = label + " ".join(f"{b:02x}" for b in BIG)
        assert withhold_dumps(spaced) == (label + WITHHELD, 1), label
    rows = [f"row {i}: {KB[i : i + 16].hex()}" for i in range(0, 1024, 16)]
    held, count = withhold_dumps("\n".join(rows))
    assert (held, count) == ("\n".join(f"row {i}: {WITHHELD}" for i in range(0, 1024, 16)), 1)


def test_two_colon_separated_values_pass() -> None:
    for text in ("ratio 16: 9", "at 10: 30 and 11: 45", "build 12 : 34 done", "a: 1, b: 2"):
        assert withhold_dumps(text) == (text, 0)


def test_dates_times_and_dashed_numbers_pass() -> None:
    r = random.Random(4)
    dates = [f"2026-{r.randint(1, 12):02d}-{r.randint(1, 28):02d}" for _ in range(20)]
    times = [f"{d} {r.randint(0, 23):02d}:{r.randint(0, 59):02d}:00" for d in dates]
    numbers = [
        f"{r.randint(1000, 9999)}-{r.randint(1000, 9999)}-{r.randint(1000, 9999)}" for _ in dates
    ]
    for text in (
        str(dates),
        "\n".join(dates),
        "\n".join(times),
        "\n".join(f"{d}T10:00:00Z" for d in dates),
        "\n".join(f"order {n} shipped" for n in numbers),
        "\n".join(numbers),
    ):
        assert withhold_dumps(text) == (text, 0)


def test_short_hashes_and_seven_digit_numbers_pass() -> None:
    short = [hashlib.sha1(str(i).encode()).hexdigest()[:7] for i in range(12)]
    for text in ("\n".join(short), "\n".join(str(1_000_000 + 7_919 * i) for i in range(12))):
        assert withhold_dumps(text) == (text, 0)


# (label, piece): the line prints label + piece.
LABELLED: dict[str, Callable[[int, int, bytes], tuple[str, str]]] = {
    "row": lambda i, n, chunk: (f"row {i}: ", chunk.hex()),
    "chunk": lambda i, n, chunk: (f"chunk {n}: ", chunk.hex()),
    "log record": lambda i, n, chunk: ("DEBUG    app.reader:reader.py:42 chunk ", chunk.hex()),
    "repr": lambda i, n, chunk: (f"offset {i}: {repr(chunk)[:2]}", repr(chunk)[2:]),
}


@pytest.mark.parametrize("per_line", [16, 32])
@pytest.mark.parametrize("form", sorted(LABELLED))
def test_labelled_lines_withheld_as_one_run(form: str, per_line: int) -> None:
    # One piece per line after the same label, numbers aside: one run, as a bare dump is.
    # Each piece goes and each label stays.
    rows = [
        LABELLED[form](i, n, KB[i : i + per_line]) for n, i in enumerate(range(0, 1024, per_line))
    ]
    held, count = withhold_dumps(wrap("\n".join(label + piece for label, piece in rows)))
    assert (held, count) == (wrap("\n".join(label + WITHHELD for label, _ in rows)), 1)
    assert rebuilt(KB, held) == 0


def test_request_log_lines_keep_their_labels() -> None:
    statuses = (200, 500, 404, 200)
    ids = [random.Random(s + i).randbytes(16).hex() for i, s in enumerate(statuses)]
    text = "\n".join(f"GET /items {s} trace_id={t}" for s, t in zip(statuses, ids, strict=True))
    held, count = withhold_dumps(text)
    assert count == 1
    assert held == "\n".join(f"GET /items {s} trace_id={WITHHELD}" for s in statuses)


def test_hash_listings_pass() -> None:
    # A hash first and a path after it, or different labels: these name files and commits.
    sha256 = [hashlib.sha256(f"file {i}".encode()).hexdigest() for i in range(4)]
    sha1 = [hashlib.sha1(f"file {i}".encode()).hexdigest() for i in range(4)]
    for text in (
        "\n".join(f"{h}  dist/acme_billing-{i}.tar.gz" for i, h in enumerate(sha256)),
        "\n".join(f"{h} *dist/acme_billing-{i}.whl" for i, h in enumerate(sha256)),
        "\n".join(f"100644 blob {h}\tsrc/acme/retry_{i}.py" for i, h in enumerate(sha1)),
        f"expected sha256: {sha256[0]}\nactual sha256:   {sha256[1]}",
        f"Expected: {sha1[0]}\nActual:   {sha1[1]}",
    ):
        assert withhold_dumps(text) == (text, 0)


# From a real `pytest -vv` run (header made synthetic): a list of UUIDs compared and printed.
PYTEST_UUIDS = """\
============================= test session starts ==============================
platform linux -- Python 3.12.13, pytest-9.2.0, pluggy-1.7.0 -- /usr/local/bin/python3
rootdir: /app
collecting ... collected 2 items

test_ids.py::test_ids FAILED                                             [ 50%]
test_ids.py::test_json FAILED                                            [100%]

=================================== FAILURES ===================================
___________________________________ test_ids ___________________________________

    def test_ids():
        got = IDS[:3] + [str(uuid.UUID(int=r.getrandbits(128), version=4))]
>       assert got == IDS
E       AssertionError: assert ['21636369-8b52-4b4a-97b7-50923ceb3ffd', \
'795b929e-9a9a-40fd-aa7b-5bf55eb561a4', '9b08923d-10c6-4fd9-94b2-b8fda02f34a6', \
'31162427-3bfd-4d33-8d00-38ec42650644'] == ['21636369-8b52-4b4a-97b7-50923ceb3ffd', \
'795b929e-9a9a-40fd-aa7b-5bf55eb561a4', '9b08923d-10c6-4fd9-94b2-b8fda02f34a6', \
'781f9c58-d664-4fa9-a8a8-529f035efa25']
E         
E         At index 3 diff: '31162427-3bfd-4d33-8d00-38ec42650644' != \
'781f9c58-d664-4fa9-a8a8-529f035efa25'
E         
E         Full diff: (-: missing in left side, +: extra in left side)
E           [
E               '21636369-8b52-4b4a-97b7-50923ceb3ffd',
E               '795b929e-9a9a-40fd-aa7b-5bf55eb561a4',
E               '9b08923d-10c6-4fd9-94b2-b8fda02f34a6',
E         -     '781f9c58-d664-4fa9-a8a8-529f035efa25',
E         +     '31162427-3bfd-4d33-8d00-38ec42650644',
E           ]

test_ids.py:6: AssertionError
__________________________________ test_json ___________________________________

    def test_json():
        print(json.dumps(IDS, indent=2))
        print(json.dumps([{"id": i} for i in IDS], indent=2))
>       assert False
E       assert False

test_ids.py:10: AssertionError
----------------------------- Captured stdout call -----------------------------
[
  "21636369-8b52-4b4a-97b7-50923ceb3ffd",
  "795b929e-9a9a-40fd-aa7b-5bf55eb561a4",
  "9b08923d-10c6-4fd9-94b2-b8fda02f34a6",
  "781f9c58-d664-4fa9-a8a8-529f035efa25"
]
[
  {
    "id": "21636369-8b52-4b4a-97b7-50923ceb3ffd"
  },
  {
    "id": "795b929e-9a9a-40fd-aa7b-5bf55eb561a4"
  },
  {
    "id": "9b08923d-10c6-4fd9-94b2-b8fda02f34a6"
  },
  {
    "id": "781f9c58-d664-4fa9-a8a8-529f035efa25"
  }
]
21636369-8b52-4b4a-97b7-50923ceb3ffd
795b929e-9a9a-40fd-aa7b-5bf55eb561a4
9b08923d-10c6-4fd9-94b2-b8fda02f34a6
=========================== short test summary info ============================
FAILED test_ids.py::test_ids - AssertionError: assert ['21636369-8b52-4b4a-97b7-50923ceb3ffd'\
, '795b929e-9a9a-40fd-aa7b-5bf55eb561a4', '9b08923d-10c6-4fd9-94b2-b8fda02f34a6', \
'31162427-3bfd-4d33-8d00-38ec42650644'] == ['21636369-8b52-4b4a-97b7-50923ceb3ffd', \
'795b929e-9a9a-40fd-aa7b-5bf55eb561a4', '9b08923d-10c6-4fd9-94b2-b8fda02f34a6', \
'781f9c58-d664-4fa9-a8a8-529f035efa25']
FAILED test_ids.py::test_json - assert False
============================== 2 failed in 0.24s ===============================
"""


def test_uuids_pass() -> None:
    assert withhold_dumps(PYTEST_UUIDS) == (PYTEST_UUIDS, 0)
    ids = [str(uuid.UUID(int=random.Random(i).getrandbits(128), version=4)) for i in range(8)]
    for text in ("\n".join(ids), str(ids), "\n".join(f"job {i} done" for i in ids)):
        assert withhold_dumps(text) == (text, 0)


@pytest.mark.parametrize(
    "joiner", ["\u200b", "\u2060", "\ufeff", "\u00ad"], ids=["ZWSP", "WJ", "BOM", "SHY"]
)
def test_format_characters_do_not_hide_a_dump(joiner: str) -> None:
    # The redactor's view A drops format characters, which would put the dump back together.
    held, count = withhold_dumps(wrap(joiner.join(f"{b:02x}" for b in BIG)))
    assert count >= 1
    assert rebuilt(BIG, held) == 0


def test_fullwidth_hex_and_split_base64_withheld() -> None:
    fullwidth = BIG.hex().translate({ord(c): ord(c) + 0xFEE0 for c in "0123456789abcdef"})
    held, count = withhold_dumps(wrap(fullwidth))
    assert count >= 1 and rebuilt(BIG, held) == 0
    b64 = base64.b64encode(BIG).decode()
    split = "\u200b".join(b64[i : i + 8] for i in range(0, len(b64), 8))
    held, count = withhold_dumps(wrap(split))
    assert count >= 1 and not leftovers(b64, normalize(held), 16)


def test_text_with_nothing_withheld_comes_back_unchanged() -> None:
    text = "\ufb01le \uff21\uff22\uff23 caf\u00e9\u200b retried in 5\u2009s"
    assert withhold_dumps(text) == (text, 0)


GLUED = [
    "env: AKIAABCDEFGHIJKLMNOP\u200bX\n1 failed",
    "token=X\u200bsk-abcdefgh12345678\n1 failed",
    "AKIAABCDEFGHIJKLMNOP\u20609 leaked\n1 failed",
]


@pytest.mark.parametrize(
    "text", GLUED, ids=["AKIA+ZWSP+letter", "letter+ZWSP+sk-", "AKIA+WJ+digit"]
)
def test_format_characters_are_kept_for_the_redactor(text: str) -> None:
    # The redactor's view B reads a format character as a space, which is what separates a
    # key glued to a letter or digit; dropping it here would hand the redactor the glued form.
    dump = "\u200b".join(f"{b:02x}" for b in BIG)
    for output in (text, f"{text}\n{dump}"):
        held, _ = withhold_dumps(output)
        redacted = Redactor("SUP-1", b"test-secret").redact(held)
        assert "ABCDEFGHIJKLMNOP" not in redacted and "abcdefgh12345678" not in redacted
        assert "<SECRET_" in redacted
    held, count = withhold_dumps(f"{text}\n{dump}")
    assert count == 1 and held == unicodedata.normalize("NFKC", f"{text}\n{WITHHELD}")


ENCODINGS: dict[str, Callable[[bytes], str]] = {
    "hex": bytes.hex,
    "base64": lambda d: base64.b64encode(d).decode(),
}


@pytest.mark.parametrize("joiner", ["\u200b", "\u2060"], ids=["ZWSP", "WJ"])
@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
def test_a_format_character_does_not_glue_a_dump_to_a_word(joiner: str, encoding: str) -> None:
    # View A drops the format character, which glues the dump to the word; view B reads it
    # as a space, and finds the dump there.
    dump = ENCODINGS[encoding](BIG)
    for line in (
        f"data{joiner}{dump}",
        f"E       AssertionError: assert data{joiner}{dump} == b''",
    ):
        held, count = withhold_dumps(wrap(line))
        assert count == 1, line
        assert not leftovers(dump, held, 16), line
        assert held.startswith(PRE + "\n") and held.endswith("\n" + POST)


@pytest.mark.parametrize("joiner", ["\u200b", "\u2060"], ids=["ZWSP", "WJ"])
def test_the_word_and_its_format_character_stay(joiner: str) -> None:
    line = f"data{joiner}{BIG.hex()}"
    assert withhold_dumps(line) == (f"data{joiner}{WITHHELD}", 1)


def test_a_dump_glued_to_a_word_without_a_format_character_is_unchanged() -> None:
    # No format character, no view B: hex glued to a word passes (a known limit), and
    # random-looking base64 glued to one is still random-looking base64.
    hexed = "data" + BIG.hex()
    assert withhold_dumps(hexed) == (hexed, 0)
    assert withhold_dumps("data" + base64.b64encode(BIG).decode()) == (WITHHELD, 1)


@pytest.mark.parametrize(
    "text", GLUED, ids=["AKIA+ZWSP+letter", "letter+ZWSP+sk-", "AKIA+WJ+digit"]
)
def test_format_characters_are_kept_beside_a_dump_view_b_finds(text: str) -> None:
    held, count = withhold_dumps(f"{text}\ndata\u200b{BIG.hex()}")
    assert count == 1
    assert held == unicodedata.normalize("NFKC", f"{text}\ndata\u200b{WITHHELD}")
    redacted = Redactor("SUP-1", b"test-secret").redact(held)
    assert "ABCDEFGHIJKLMNOP" not in redacted and "abcdefgh12345678" not in redacted
    assert "<SECRET_" in redacted


@pytest.mark.parametrize(
    "line",
    [
        f"key: AKIAABCDEFGHIJKLMNOP\u200b{BIG.hex()}",
        f"{BIG.hex()}\u200bsk-abcdefgh12345678",
        f"data\u2060{BIG.hex()}\u2060AKIAABCDEFGHIJKLMNOP",
    ],
    ids=["AKIA+ZWSP+dump", "dump+ZWSP+sk-", "word+WJ+dump+WJ+AKIA"],
)
def test_a_secret_glued_to_a_dump_by_a_format_character_is_still_redacted(line: str) -> None:
    # The dump goes and the format character beside it stays, so the redactor's view B
    # still finds the key's edge.
    held, count = withhold_dumps(f"{line}\n1 failed")
    assert count == 1 and BIG.hex()[:16] not in held
    redacted = Redactor("SUP-1", b"test-secret").redact(held)
    assert "ABCDEFGHIJKLMNOP" not in redacted and "abcdefgh12345678" not in redacted
    assert "<SECRET_" in redacted


def test_a_format_character_inside_a_hash_or_uuid_does_not_make_a_dump() -> None:
    # View B drops one inside a hex group or UUID of view A, as view A does: read as a space,
    # it would split them into pieces that add up to a dump.
    ids = [str(uuid.UUID(int=random.Random(i).getrandbits(128), version=4)) for i in range(8)]
    sha256 = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    for text in (
        "\n".join(f"E    '{i[:20]}\u200b{i[20:]}'," for i in ids),
        "\n".join(f"{i[:9]}\u2060{i[9:]}" for i in ids),
        f"sha256 of the bundle:\n{sha256[:-1]}\u2060{sha256[-1]}\nimage: acme-api",
    ):
        assert withhold_dumps(text) == (text, 0)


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

# README: no fragment over 32 bytes reaches the model. Each window is at most the fewest
# characters its shape prints 32 bytes in, so such a fragment always holds a slice that long:
# 43 for base64 (4 characters for 3 bytes), 32 for a bytes repr or raw text (a printable
# byte is 1 character). Every other shape needs 64 or more (2 hex digits or 3 list
# characters a byte, and an xxd or hexdump -C text column holds only 16 bytes a line).
WINDOW = {"base64": 43, "base64 url-safe": 43, "base64 wrapped": 43, "bytes repr": 32, "raw": 32}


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
    assert not leftovers(printed, held, WINDOW.get(shape, 64))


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
    "ab-" * 6_666,
    "0-" * 10_000,
    "\\x" * 10_000,
    "\\xab" * 5_000,
    ("21636369-8b52-4b4a-97b7-50923ceb3ffd-" * 541)[:20_000],
    ("row 1: " + "ab" * 16 + "\n") * 500,
    ("x" * 47 + ": " + "ab" * 8 + "\n") * 300,
    ("row 1: " + "ab" * 8 + "  " + "." * 40 + "\n") * 270,
    ("row 1: " + "ab" * 8 + " " * 60 + "\n") * 230,
    "\u200b".join(["ab"] * 6_667),
    "\uff41" * 20_000,
    "12345678\n" * 2_222,
    "\ufdfa" * 20_000,
    "\u3300" * 20_000,
    "a\u200b" * 10_000,
    ("row 1:\u200b " + "ab" * 16 + "\n") * 480,
    "\u200b".join(["ab"] * 6_000) + "\u200bAKIAABCDEFGHIJKLMNOP",
    "ab12-" * 4_000,
    "abcd-ef01-" * 2_000,
    "ab: " * 5_000,
    "ab : " * 4_000,
    "ab: ab :" * 2_500,
    ("row 12: " + "ab: " * 8 + "\n") * 480,
    ("data\u200b" + "ab" * 8 + "\n") * 900,
    ("ab" * 33 + "\u200b zz ") * 280,
    "21636369-8b52\u200b-4b4a-97b7-50923ceb3ffd " * 520,
    "x\u200b" * 10_000,
]


@pytest.mark.parametrize("text", ADVERSARIAL, ids=range(len(ADVERSARIAL)))
def test_withhold_dumps_is_linear_on_adversarial_tails(text: str) -> None:
    assert len(text) <= 20_000
    start = time.perf_counter()
    withhold_dumps(text)
    assert time.perf_counter() - start < 1.0
