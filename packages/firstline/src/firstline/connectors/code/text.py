"""Pre-scrub and text helpers for the read-only code reader.

`prescrub` removes secrets the general redactor cannot see (PEM private keys and hard-coded
credential literals, plus every other copy of such a literal in the file) before code
reaches a model, keeping the number of lines unchanged so line numbers stay valid. Helpers
here also cover binary detection, decoding and line numbering; `split_lines` and
`line_starts`/`line_of` agree on what a line is.
"""

from __future__ import annotations

import re
import time
from bisect import bisect_right
from collections.abc import Callable

import regex

from firstline.safety.redact import RedactionError

MARK_PRIVATE_KEY = "<REDACTED_PRIVATE_KEY>"
MARK_CREDENTIAL = "<REDACTED_CREDENTIAL>"

SCRUB_TIMEOUT_S = 1.0
MAX_SWEEP_VALUES = 500  # distinct pre-scrubbed values per text; more fails closed
_MIN_VALUE_CHARS = 8
CONFIG_SUFFIXES = (
    ".yaml",
    ".yml",
    ".ini",
    ".cfg",
    ".conf",
    ".properties",
    ".toml",
    ".env",
    ".envrc",
    ".sh",
    ".bash",
    ".zsh",
    ".dockerfile",
)

_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
    r"(?:.*?-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|.*\Z)",
    re.DOTALL,
)

_KEYWORDS = (
    r"secret|passw(?:or)?d|passwd|pwd|token|api[_-]?key|apikey|access[_-]?key"
    r"|private[_-]?key|credential|auth"
)

# A key is a whole identifier run that contains a keyword, then an optional closing quote
# and `]` (`os.environ["DB_PASSWORD"] = ...`, `cfg['api_key'] = ...`). The lookbehind
# forbids mid-run starts, the lookahead stays inside the run and every quantifier is
# possessive, so each run is examined once (linear). A non-credential key never consumes
# input, so a later credential on the same line is still found.
_KEY_RUN = r"(?<![\w.-])(?=[\w.-]*?(?:" + _KEYWORDS + r"))[\w.-]++" + r"""["'`]?+\]?+[ \t]*+"""
_QUOTED = regex.compile(
    _KEY_RUN
    + r"""(?::=|=>|[:=])[ \t]*+(?:"(?P<v1>[^"\r\n]{8,}+)"|'(?P<v2>[^'\r\n]{8,}+)'"""
    + r"""|`(?P<v3>[^`\r\n]{8,}+)`)""",
    regex.IGNORECASE,
)
_UNQUOTED = regex.compile(
    _KEY_RUN + r"""[:=][ \t]*+(?P<v>[^\s'"`][^\r\n]{7,}+)""", regex.IGNORECASE
)
_MARKER_RE = re.compile("|".join(map(re.escape, (MARK_PRIVATE_KEY, MARK_CREDENTIAL))))
_COVERED = re.compile(rb"\x01+")


def _mark_pem(match: re.Match[str]) -> str:
    return "\n".join(MARK_PRIVATE_KEY for _ in match.group(0).split("\n"))


def _replace_group(match: regex.Match[str], name: str, found: set[str], token: bool) -> str:
    """The match with group `name` replaced by the marker; records what was replaced.

    With `token` (unquoted values) the value's first whitespace-delimited token is
    recorded too, since it often reappears alone (`password: hunter2hunter2 # note`).
    """
    whole = match.group(0)
    start = match.start(name) - match.start()
    end = match.end(name) - match.start()
    value = whole[start:end]
    stripped = value.strip()
    if len(stripped) < _MIN_VALUE_CHARS:
        return whole
    found.add(stripped)
    first = stripped.split(None, 1)[0]
    if token and len(first) >= _MIN_VALUE_CHARS:
        found.add(first)
    lead = len(value) - len(value.lstrip())
    return (
        whole[:start] + value[:lead] + MARK_CREDENTIAL + value[lead + len(stripped) :] + whole[end:]
    )


def _quoted_marker(found: set[str]) -> Callable[[regex.Match[str]], str]:
    def mark(match: regex.Match[str]) -> str:
        for name in ("v1", "v2", "v3"):
            if match[name] is not None:
                return _replace_group(match, name, found, token=False)
        return match.group(0)

    return mark


def _unquoted_marker(found: set[str]) -> Callable[[regex.Match[str]], str]:
    def mark(match: regex.Match[str]) -> str:
        return _replace_group(match, "v", found, token=True)

    return mark


def _left(deadline: float) -> float:
    """Seconds left of the pre-scrub budget; `RedactionError` (fail closed) once spent."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RedactionError("code pre-scrub timed out")
    return remaining


def _sweep(text: str, values: set[str], deadline: float) -> str:
    """`text` with every remaining copy of a pre-scrubbed value replaced by the marker.

    A value is replaced as a plain, case-sensitive substring wherever it occurs; copies
    that overlap or touch merge into one marker, so a shorter value inside a longer one
    leaves nothing behind. Existing markers are never rewritten (a value may occur inside
    one, such as `REDACTED`). Values never hold a line break, so the line count stays.
    Raises `RedactionError` for more than `MAX_SWEEP_VALUES` values or past `deadline`.
    """
    values = {v for v in values if "\n" not in v and "\r" not in v}
    if not values:
        return text
    if len(values) > MAX_SWEEP_VALUES:
        raise RedactionError("too many credential values to pre-scrub")
    covered = bytearray(len(text))  # 1 where a copy of some value lies
    for value in sorted(values, key=len, reverse=True):
        _left(deadline)
        ones = b"\x01" * len(value)
        at = text.find(value)
        copies = 0
        while at != -1:
            covered[at : at + len(value)] = ones
            at = text.find(value, at + 1)  # overlapping copies too
            copies += 1
            if copies % 4096 == 0:
                _left(deadline)
    for marker in _MARKER_RE.finditer(text):
        covered[marker.start() : marker.end()] = bytes(marker.end() - marker.start())
    out: list[str] = []
    pos = 0
    for run in _COVERED.finditer(covered):
        out.append(text[pos : run.start()])
        out.append(MARK_CREDENTIAL)
        pos = run.end()
    out.append(text[pos:])
    return "".join(out)


def _is_config_file(path: str) -> bool:
    base = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return (
        base.endswith(CONFIG_SUFFIXES)
        or base == "dockerfile"
        or base.startswith(("dockerfile.", ".env."))
    )


def prescrub(text: str, path: str, *, timeout_s: float | None = None) -> str:
    """Remove private keys and credential literals, preserving the line count.

    Every replaced credential value (and, for an unquoted value, its first token) of at
    least 8 characters is then swept out of the whole text, so its other copies (a
    connection URL, a comment, a second copy on the line) go too. `timeout_s` (default
    `SCRUB_TIMEOUT_S`) bounds the whole scrub. Raises RedactionError (fail closed) when it
    runs out or a text holds more than `MAX_SWEEP_VALUES` distinct values.
    """
    deadline = time.monotonic() + (SCRUB_TIMEOUT_S if timeout_s is None else timeout_s)
    found: set[str] = set()
    out = _PEM.sub(_mark_pem, text)
    try:
        out = _QUOTED.sub(_quoted_marker(found), out, timeout=_left(deadline))
        if _is_config_file(path):
            out = _UNQUOTED.sub(_unquoted_marker(found), out, timeout=_left(deadline))
    except TimeoutError as exc:
        raise RedactionError("code pre-scrub timed out") from exc
    return _sweep(out, found, deadline)


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8000]


def decode(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    return text.removeprefix("\ufeff")


def split_lines(text: str) -> list[str]:
    if not text:
        return []
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def line_starts(text: str) -> list[int]:
    """Offset of the first character of each line, matching `split_lines` numbering."""
    if not text:
        return []
    starts = [0]
    for i, ch in enumerate(text):
        if ch == "\n" and i + 1 < len(text):
            starts.append(i + 1)
    return starts


def line_of(starts: list[int], pos: int) -> int:
    """1-based line number containing character offset `pos`."""
    return max(1, bisect_right(starts, pos))


def snippet_window(line: str, pos: int, width: int) -> str:
    if len(line) <= width:
        return line.strip()
    begin = min(max(0, pos - width // 4), len(line) - width)
    return line[begin : begin + width].strip()
