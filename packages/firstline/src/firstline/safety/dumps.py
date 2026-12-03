"""Byte dumps held back from test output (PLAN.md F13).

A test tree holds the real repository's binary files, which the build agent never sees
through Read, Grep or Glob. A test it writes can still print one, and redaction cannot catch a
hex or base64 dump. `withhold_dumps` replaces each dump-shaped run with `WITHHELD`:

- hex: more than 32 bytes' worth of hex digits, bare (`0x` or `\\x` first, as PostgreSQL
  prints `bytea`, included) or as groups separated by spaces, colons or commas, or as byte
  pairs separated by dashes (`bytes.hex("-")`, .NET's `BitConverter`), including `xxd`,
  `hexdump -C` and `od` lines. A UUID never counts: it names something;
- base64, standard or URL-safe, encoding more than 32 bytes. The run must look random (both
  cases, short word pieces, few separators), so identifiers, paths and long test names pass,
  and a run of hex digits alone is judged as hex (a lone SHA-256 passes);
- byte escapes: 16 or more `\\xNN` escapes in one run (a `bytes` repr). `\\x1b` does not
  count: it starts a colour code in the repr of coloured text;
- byte lists: 16 or more integers from 0 to 255 in one list;
- raw bytes: a line with 8 or more replacement or control characters. Tab, a line's final
  carriage return and ANSI colour codes do not count.

The text is scanned in the redactor's normal form (`normalize`: NFKC, format characters
dropped) and comes back in it, so zero-width characters or full-width digits cannot hide a
dump that redaction would then put back together; both callers redact right after, which
gives the same form, so normal output is unchanged.

A line made of nothing but dump material (give or take an `xxd` or `hexdump` offset and text
column, quotes, brackets, commas, a `b` prefix or pytest's `E`) joins the lines next to it, so
a dump split across lines is held back as one run, even when each line alone is small. So do
lines that print one piece of 8 bytes or more after the same short label (`row 3: <hex>`, a
log record's prefix), numbers in the label aside; a hash listing (`sha256sum`, `git ls-tree`)
has text after its hash and stays. On any other line, a run that is large enough on its own
is replaced in place and the rest of the line is kept. A byte list is replaced in place only
when it is bracketed, so a coverage report's "Missing" column passes.

Pure and thread-safe: the build tools call it on a worker thread, and it never touches the
redactor. Linear in the input: no pattern nests unbounded repeats or puts two unbounded runs
over the same characters side by side, and the tool line formats are matched only on short
lines.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction

import regex

from firstline.safety.redact import normalize

__all__ = [
    "BYTE_LIST_MIN",
    "DUMP_MIN_BYTES",
    "ESCAPE_MIN",
    "RAW_MIN",
    "WITHHELD",
    "withheld_note",
    "withhold_dumps",
]

WITHHELD = "[withheld: byte dump]"
DUMP_MIN_BYTES = 33  # more than 32 bytes: hex and base64
ESCAPE_MIN = 16
BYTE_LIST_MIN = 16
RAW_MIN = 8

# The least that makes a line dump material, so that it joins the lines next to it.
_LINE_HEX_BYTES = 4
_LINE_DECIMAL_BYTES = 8  # digits alone (a date, a time of day) need more
_LINE_B64_CHARS = 16
_LINE_ESCAPES = 2
# Escapes at most this far apart are one run; a quote this close ends their bytes literal.
_ESCAPE_REACH = 16
_SEP_MAX = 8  # the longest gap between two items of a byte list
# Letters and digits a dump line may carry besides its dump: pytest's `E`, a bytes `b`.
_DECORATION_ALNUM = 2
_FORMAT_LINE_MAX = 256  # xxd, hexdump and od lines are short
_COLUMN_MAX = 64  # and so is their text column
# A labelled dump line: the label's length, the least its piece holds (8 bytes), and the
# longest text column after it.
_LABEL_MAX = 48  # pytest's log prefix, `DEBUG    app.reader:reader.py:42 `, fits
_LABEL_DUMP = Fraction(8, DUMP_MIN_BYTES)
_LABEL_COLUMN_MAX = 40

_NONE = Fraction(0)
_WHOLE = Fraction(1)

# A hex group (group `hex`), with an optional `0x` or `\x`, or a whole UUID (no group `hex`);
# never glued to a letter, digit or underscore.
_HEX = regex.compile(
    r"(?<![0-9A-Za-z_])"
    r"(?:[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
    r"|(?:0[xX]|\\x)?+(?P<hex>[0-9A-Fa-f]++))"
    r"(?![0-9A-Za-z_])"
)
_HEX_SEP = regex.compile(r"[ \t]{1,2}|[ \t]?[,:][ \t]?")
_HEX_ONLY = regex.compile(r"[0-9A-Fa-f-]++")
_HEX_LETTER = regex.compile(r"[A-Fa-f]")
_HEX_WORD = regex.compile(r"[ \t]*+[0-9A-Fa-f]{7,8}+[ \t]*+")
# An `xxd` (`00000000: 8950`), `hexdump -C` (`00000000  89 50`) or `od` offset.
_OFFSET = regex.compile(
    r"[ \t]*+(?:0[xX])?+[0-9A-Fa-f]{4,16}+(?::[ \t]?|[ \t]{1,2})(?=[0-9A-Fa-f])"
)
_B64 = regex.compile(r"([A-Za-z0-9+/_-]++)={0,2}+")
# How identifiers split: `HTTPConnectionPool2` is `HTTP`, `Connection`, `Pool`, `2`.
_PIECE = regex.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+")
_WORD = regex.compile(r"[A-Z]?[a-z]{2,}")
_ESC = regex.compile(r"\\x(?!1[bB])[0-9A-Fa-f]{2}")
_INT = regex.compile(r"(?<![\w.+-])(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])(?![\w.])")
_LIST_SEP = regex.compile(r"[ \t]*+,[ \t]*+|[ \t]++")
# A label's numbers (`row 3`, `reader.py:42`, `0x00a0`), which change from line to line.
_NUMBER = regex.compile(r"(?<![0-9A-Za-z_])(?:0[xX][0-9A-Fa-f]++|[0-9]++)(?![0-9A-Za-z_])")
# A text column after a labelled piece: two spaces or a bar first, as `xxd` and `hexdump -C`.
_COLUMN = regex.compile(r"[ \t]{2,}+\S.{0,31}|[ \t]*+\|.{0,33}")
# A control or replacement character (group 1), unless it opens an ANSI colour code.
_BAD = regex.compile(r"\x1b\[[0-?]*+[ -/]*+[@-~]|([\x00-\x08\x0b-\x1f\x7f-\x9f\ufffd])")


@dataclass(frozen=True, slots=True)
class _Span:
    """A run of dump material on one line. Scores are shares of a run worth holding back."""

    start: int
    end: int
    score: Fraction
    inline: Fraction  # held back in place at 1 or more (0: only as a whole line)
    piece: bool  # enough to make a line dump material


@dataclass(frozen=True, slots=True)
class _Line:
    full: bool  # nothing but dump material: joins the full lines next to it
    label: str | None  # a labelled dump piece: joins the lines next to it with the same label
    score: Fraction  # what the line adds to a run of lines
    spans: tuple[_Span, ...]  # non-overlapping, in order


def withhold_dumps(text: str) -> tuple[str, int]:
    """`text` in the redactor's normal form with each dump-shaped run replaced by `WITHHELD`,
    and how many were replaced."""
    if not text.isascii():
        text = normalize(text)
    lines = text.split("\n")
    scans = [_scan(line) for line in lines]
    out: list[str] = []
    count = 0
    i = 0
    while i < len(lines):
        first = scans[i]
        j, total = i, _NONE
        if first.full or first.label is not None:
            while j < len(lines) and (scans[j].full, scans[j].label) == (first.full, first.label):
                total += scans[j].score
                j += 1
        # One labelled line is left to the in-place pass, which keeps its label.
        if total >= _WHOLE and (first.full or j - i > 1):
            out.append(WITHHELD)
            count += 1
            i = j
            continue
        for k in range(i, max(j, i + 1)):
            kept, n = _in_place(lines[k], scans[k].spans)
            out.append(kept)
            count += n
        i = max(j, i + 1)
    return "\n".join(out), count


def withheld_note(count: int) -> str:
    """What the model is told when `count` runs were held back."""
    dumps = "dump" if count == 1 else "dumps"
    return (
        f"[{count} byte {dumps} withheld: Firstline does not show binary file content to the model]"
    )


def _scan(line: str) -> _Line:
    body = line[:-1] if line.endswith("\r") else line
    bad = sum(1 for m in _BAD.finditer(body) if m.group(1) is not None)
    if bad >= RAW_MIN:
        return _Line(True, None, Fraction(bad, RAW_MIN), ())
    if body.strip() == "*":  # hexdump's mark for repeated lines
        return _Line(True, None, _NONE, ())
    if _HEX_WORD.fullmatch(body):  # 4 bytes, or the offset that ends an xxd or hexdump dump
        return _Line(True, None, Fraction(len(body.strip()) // 2, DUMP_MIN_BYTES), ())
    offset = _offset_line(body)
    if offset is not None:
        return _Line(True, None, offset, ())
    spans = _merge([*_hex(body), *_base64(body), *_escapes(body), *_lists(body)])
    score = sum((s.score for s in spans), _NONE)
    if any(s.piece for s in spans) and _alnum_outside(body, spans) <= _DECORATION_ALNUM:
        return _Line(True, None, score, spans)
    label = _label(body, spans)
    if label is not None:
        return _Line(False, label, spans[-1].inline, spans)
    return _Line(False, None, score, spans)


def _label(line: str, spans: tuple[_Span, ...]) -> str | None:
    """What labels a line that prints one dump piece of 8 bytes or more after a short label,
    with nothing after the piece but closing punctuation or a text column: the label's
    letters, its numbers left out (`row 3: ` and `row 4: ` match). None for any other line,
    a hash listing (hash first, then a path) among them."""
    if not spans or spans[-1].inline < _LABEL_DUMP:
        return None
    piece = spans[-1]
    label = line[: piece.start].strip()
    if not label or len(label) > _LABEL_MAX:
        return None
    rest = line[piece.end :]
    closing = rest.strip()
    if (len(closing) > 3 or any(map(str.isalnum, closing))) and (
        len(rest) > _LABEL_COLUMN_MAX or not _COLUMN.fullmatch(rest)
    ):
        return None
    return "".join(filter(str.isalpha, _NUMBER.sub("", label)))


def _offset_line(line: str) -> Fraction | None:
    """The bytes of an `xxd`, `hexdump -C` or `od` line: an offset, hex groups, then maybe a
    text column (`xxd` puts it after two spaces, `hexdump -C` between bars; a bar can also be
    a byte in `xxd`'s column, and two spaces part `hexdump -C`'s groups, so each is tried)."""
    if len(line) > _FORMAT_LINE_MAX:
        return None
    m = _OFFSET.match(line)
    if m is None:
        return None
    best: Fraction | None = None
    for column in (line.find("  ", m.end()), line.find("|", m.end()), len(line)):
        if column < 0 or len(line) - column > _COLUMN_MAX:
            continue
        groups = line[m.end() : column].rstrip(" \t")
        runs = list(_hex_runs(groups))
        if len(runs) == 1 and runs[0][:2] == (0, len(groups)):
            size = Fraction(runs[0][2] // 2, DUMP_MIN_BYTES)
            best = size if best is None else max(best, size)
    return best


def _hex_runs(line: str) -> Iterator[tuple[int, int, int]]:
    """(start, end, hex digits) of each run of hex groups. Groups join a run only when both
    have an even number of digits and a space, colon or comma separates them, or a dash
    separates two byte pairs (`38-b4`, never a date's `2026-12`). A UUID ends a run."""
    start = end = digits = last = 0  # last: the run's last group's digits (0: no run)
    for m in _HEX.finditer(line):
        group = m.group("hex")
        if group is None:  # a UUID
            if last:
                yield start, end, digits
            last = 0
            continue
        n = len(group)
        if last and _joins(line[end : m.start()], last, n):
            end, digits = m.end(), digits + n
        else:
            if last:
                yield start, end, digits
            start, end, digits = m.start(), m.end(), n
        last = n
    if last:
        yield start, end, digits


def _joins(gap: str, before: int, after: int) -> bool:
    if before % 2 or after % 2 or len(gap) > 3:
        return False
    if gap == "-":
        return before == after == 2
    return _HEX_SEP.fullmatch(gap) is not None


def _hex(line: str) -> Iterator[_Span]:
    for start, end, digits in _hex_runs(line):
        size = digits // 2
        score = Fraction(size, DUMP_MIN_BYTES)
        least = _LINE_HEX_BYTES if _HEX_LETTER.search(line, start, end) else _LINE_DECIMAL_BYTES
        yield _Span(start, end, score, score, size >= least)


def _base64(line: str) -> Iterator[_Span]:
    for m in _B64.finditer(line):
        core = m.group(1)
        if len(core) >= _LINE_B64_CHARS and _looks_random(core):
            score = Fraction(len(core) * 3 // 4, DUMP_MIN_BYTES)
            yield _Span(m.start(), m.end(), score, score, True)


def _looks_random(core: str) -> bool:
    """Base64 of binary data, not a word, an identifier, a path or a hash in hex.

    Random base64 is about 40% upper case and 40% lower case, rarely holds a separator, and
    splits into very short pieces (`aB3xQ` is four): few of its characters sit in words of
    two lower-case letters or more. Identifiers and paths split into whole words, which hold
    most of their characters, and their separators come every few characters.
    """
    n = len(core)
    if _HEX_ONLY.fullmatch(core):
        return False  # hex digits (a hash, a UUID): judged as hex
    upper = sum(map(str.isupper, core))
    lower = sum(map(str.islower, core))
    if upper * 8 < n or lower * 8 < n:
        return False
    seps = core.count("_") + core.count("-") + core.count("/")
    if seps * 6 > n:
        return False
    alnum = n - seps - core.count("+")
    if len(_PIECE.findall(core)) * 4 < alnum:
        return False
    return sum(map(len, _WORD.findall(core))) * 5 < alnum * 4


def _escapes(line: str) -> Iterator[_Span]:
    start = end = n = 0
    for m in _ESC.finditer(line):
        if n and m.start() - end <= _ESCAPE_REACH:
            end, n = m.end(), n + 1
        else:
            if n:
                yield _escape_run(line, start, end, n)
            start, end, n = m.start(), m.end(), 1
    if n:
        yield _escape_run(line, start, end, n)


def _escape_run(line: str, start: int, end: int, n: int) -> _Span:
    """The run widened to its bytes literal's quotes when they are close, so the printable
    bytes at either end of the literal go with it."""
    head = max(0, start - _ESCAPE_REACH)
    before = line[head:start]
    quote = max(before.rfind("'"), before.rfind('"'))
    if quote >= 0:
        start = head + quote + 1
    after = line[end : end + _ESCAPE_REACH]
    quotes = [i for i in (after.find("'"), after.find('"')) if i >= 0]
    if quotes:
        end += min(quotes)
    score = Fraction(n, ESCAPE_MIN)
    return _Span(start, end, score, score, n >= _LINE_ESCAPES)


def _lists(line: str) -> Iterator[_Span]:
    start = end = n = 0
    for m in _INT.finditer(line):
        gap = line[end : m.start()]
        if n and len(gap) <= _SEP_MAX and _LIST_SEP.fullmatch(gap):
            end, n = m.end(), n + 1
        else:
            if n:
                yield _list_run(line, start, end, n)
            start, end, n = m.start(), m.end(), 1
    if n:
        yield _list_run(line, start, end, n)


def _list_run(line: str, start: int, end: int, n: int) -> _Span:
    before = line[max(0, start - _SEP_MAX) : start].rstrip(" \t")
    after = line[end : end + _SEP_MAX].lstrip(" \t")
    bracketed = before.endswith(("[", "(")) or after.lstrip(", \t").startswith(("]", ")"))
    score = Fraction(n, BYTE_LIST_MIN)
    piece = n >= 2 or bracketed or after.startswith(",")
    return _Span(start, end, score, score if bracketed else _NONE, piece)


def _merge(spans: list[_Span]) -> tuple[_Span, ...]:
    """Overlapping runs (one stretch read as two shapes) become one, scored as the larger."""
    out: list[_Span] = []
    for s in sorted(spans, key=lambda s: s.start):
        if out and s.start < out[-1].end:
            last = out[-1]
            out[-1] = _Span(
                last.start,
                max(last.end, s.end),
                max(last.score, s.score),
                max(last.inline, s.inline),
                last.piece or s.piece,
            )
        else:
            out.append(s)
    return tuple(out)


def _alnum_outside(line: str, spans: tuple[_Span, ...]) -> int:
    count = pos = 0
    for s in spans:
        count += sum(map(str.isalnum, line[pos : s.start]))
        if count > _DECORATION_ALNUM:
            return count
        pos = s.end
    return count + sum(map(str.isalnum, line[pos:]))


def _in_place(line: str, spans: tuple[_Span, ...]) -> tuple[str, int]:
    parts: list[str] = []
    pos = n = 0
    for s in spans:
        if s.inline >= _WHOLE:
            parts += (line[pos : s.start], WITHHELD)
            pos = s.end
            n += 1
    if not n:
        return line, 0
    parts.append(line[pos:])
    return "".join(parts), n
