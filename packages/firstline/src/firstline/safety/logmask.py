"""Masking of raw log lines before anything reaches a model (spec L13, L14).

`template_of` reduces a line to an "error kind": URLs, secrets after credential keys, every
`safety.redact` detector hit, base64-like tokens, UUIDs, MAC addresses, timestamps, IPv6 and
dotted quads become `<KIND>` markers, and identifier-like words become `<NUM>`, `<HEX>`,
`<TOKEN>` or `<ID>`. It fails closed: if a redact detector still matches the result (also with
the markers glued to their neighbours), the template is `<UNPARSEABLE>`. `mask_sample` keeps
the case-stable `<KIND_xxxxxx>` placeholders of the `Redactor` and masks identifiers around
them; it returns None rather than a doubtful sample.

Input is prepared first: NFKC, format characters, ANSI escapes and other control characters
(except tab, newline and carriage return) are dropped, so nothing can split a value in two, and
`%40` is read as `@`. Both functions work on the same 1000-character window cut at whitespace,
so a truncation never leaves half of an email or token behind and a value cannot straddle a
later cut.

A value split by a line break ("john.smith\\r@acme.example") is looked for on the lines
joined with nothing and with a space. A hit across a break counts only when its part before the
break is not already covered by a hit on that line alone (ruling R17), so an email ending one
line ("bob@acme.example" then "Traceback ...") is not a split value; a counted hit makes the
template `<UNPARSEABLE>` and the sample None. Templates read the first line only. Samples show
every line, so they are stricter (ruling R18): any address-like run across a break counts, and
a sample in which a masked value ends a line that another line follows is dropped, because the
rest of the value may sit on the next line ("tok sk-abcdefgh\\rijklmnopqrst").

A value after a credential key is masked whole, in templates and samples alike: a quoted value
through its closing quote and anything glued to it, an unquoted one at least to the next
whitespace and on to the end of the line; a `,` `;` `&` ends it only when another `key=` or
`key:` pair follows. Keys match case-insensitively wherever they hold a secret word
("password", "userPassword", "accessToken", "apiKey"), with `=`, `:` or `=>` as the
separator.

IPv6 and MAC addresses are found on maximal runs of hex digits and colons (ruling R15): a run
glued to a non-hex letter or `_` ("std::bad_alloc", "Vec::new") is an identifier unless it
holds 3+ colons.

Every regex is linear-time on the capped window: single character classes under one
quantifier, fixed-width groups, and look-behinds that stop a match from starting inside a
longer run.
"""

from __future__ import annotations

import bisect
import re
import string

from firstline.safety.redact import RedactionError, Redactor, find_matches, normalize

UNPARSEABLE = "<UNPARSEABLE>"
MAX_TEMPLATE = 300
MAX_SAMPLE = 500
_MAX_LINE = 1000

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")  # tab, LF and CR are kept
_PERCENT_AT = re.compile(r"%40", re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")
_URL = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z0-9+.-]+://\S+")
_UUID = re.compile(
    r"(?<![0-9A-Za-z])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}"
    r"-[0-9A-Fa-f]{12}(?![0-9A-Za-z])"
)
# A whole MAC-like run first; the unanchored form then catches one glued to hex characters.
_MAC = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:-]){5,}[0-9A-Fa-f]{2}(?![0-9A-Fa-f])")
_MAC_GLUED = re.compile(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")
_TIMESTAMP = re.compile(
    r"(?<!\d)\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?)?(?!\d)"
    r"|(?<![\d:])\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?(?!\d)"
)
_HEX_RUN = re.compile(r"[0-9A-Fa-f:]+")  # maximal hex/colon runs (R15)
_MAC_COLON = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")
_GLUE = frozenset(string.ascii_letters) - frozenset(string.hexdigits) | {"_"}  # [G-Zg-z_]
# What `str.splitlines` breaks on; `_prepare` already drops all but \n, \r, U+2028, U+2029.
_LINE_BREAKS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
_DOTTED = re.compile(r"(?<!\d)\d+(?:\.\d+){3,}")
_BASE64 = re.compile(r"[A-Za-z0-9+/]{20,}={0,2}")

# A key holding a secret word, with no look-behind so camelCase and compound keys count
# ("userPassword", "accessToken", "apiKey", "passwordHash"); over-masking keys such as
# "next_page_token" is accepted. A key word followed by text but no separator ("token
# expired") is not a key. The rest of the key after the secret word is bounded, so a long
# run of repeated key words stays linear.
_CREDENTIAL_KEY = (
    r"(?:password|passwd|pwd|secret[_-]?key|secret|token|api[_-]?key|access[_-]?key"
    r"|private[_-]?key)[A-Za-z0-9_-]{0,32}"
)
# `=`, `:` or `=>`, after the closing quote of a quoted key; the quote may be escaped
# (`\"password\":`, JSON inside a JSON string).
_CREDENTIAL_SEPARATOR = r"(?:\\*[\"'])?\s*(?:=>|[=:])\s*"
# A `,` `;` `&` that starts another `key=`/`key:` pair (the key may be quoted, as in JSON).
# Checked on the delimiter and right after it, for a value whose first word ends with it.
_NEXT_PAIR = r"(?:[,;&]|(?<=[,;&]))\s*[\"']?[A-Za-z_][\w.-]*[\"']?\s*[=:]"
# The whole value (ruling R18(c), final review I2, and the controller's ruling on its security
# review): a quoted string through its closing quote (escapes skipped) plus anything glued to
# it; else at least the next whitespace-free run, as `\S+` did, and on across `,` `;` `&` and
# further words to the end of the line. Either stops early only where `_NEXT_PAIR` starts, so
# a secret holding a delimiter ("abc,def", "a;b&c") is masked whole.
_CREDENTIAL_VALUE = re.compile(
    rf"({_CREDENTIAL_KEY}{_CREDENTIAL_SEPARATOR})"
    rf"(?:(?:\"(?:[^\"\\]|\\.)*\"?|'(?:[^'\\]|\\.)*'?)(?:(?!{_NEXT_PAIR})\S)*"
    rf"|\S+(?:(?!{_NEXT_PAIR}).)*)",
    re.IGNORECASE,
)
_CREDENTIAL_REST = re.compile(
    rf"((?:authorization|cookie)(?![A-Za-z0-9]){_CREDENTIAL_SEPARATOR})\S.*", re.IGNORECASE
)
_BEARER = re.compile(r"(?<![A-Za-z0-9])(bearer|basic)\s+\S+", re.IGNORECASE)

# Only this module's own markers (and the redactor's case placeholders in samples) are left
# alone by the word rules; any other `<...>` is masked word by word.
_OWN_MARKER = r"<(?:URL|EMAIL|PHONE|SECRET|CARD|IP|TS|UUID|NUM|HEX|TOKEN|ID|MAC)>"
_CASE_MARKER = r"<(?:EMAIL|PHONE|SECRET|CARD|IP)_[0-9a-f]{6}>"
_ANY_MARKER = re.compile(f"{_OWN_MARKER}|{_CASE_MARKER}")
_TEMPLATE_TOKENS = re.compile(f"{_OWN_MARKER}|[A-Za-z0-9_-]+")
_SAMPLE_TOKENS = re.compile(f"{_OWN_MARKER}|{_CASE_MARKER}|[A-Za-z0-9_-]+")

_DIGITS_AND_JOINERS = re.compile(r"[0-9_-]+")
_UNIT = re.compile(r"(\d+)(ms|us|ns|s|m|h|d|kb|mb|gb|b)", re.IGNORECASE)
_HEX_PREFIXED = re.compile(r"0x[0-9A-Fa-f]+")
_HEX = re.compile(r"[0-9A-Fa-f]{8,}")
_SECRET_PREFIXES = ("sk-", "ghp_", "github_pat_", "xoxb-", "xoxp-", "AKIA")


def _prepare(message: str) -> str:
    """NFKC without format characters, ANSI escapes and control characters; `%40` as `@`."""
    text = _CONTROL.sub("", _ANSI.sub("", normalize(message)))
    return _PERCENT_AT.sub("@", text)


def _cap(text: str, limit: int) -> str:
    """At most `limit` chars, cut at whitespace so no token is left half-visible."""
    if len(text) <= limit:
        return text
    if text[limit].isspace():
        return text[:limit].rstrip()
    cut = limit
    while cut > 0 and not text[cut - 1].isspace():
        cut -= 1
    return text[:cut].rstrip()


def _window(text: str) -> str:
    """The first 1000 characters, cut at whitespace; a cut also drops the trailing digit groups.

    A card or phone number written with spaces could otherwise be split by the cut, and the
    fragment (say "4111 1111 1111") would no longer match any detector. When the cut falls on
    a line break, the last word is dropped too: it may be the first half of a value split by
    that line break ("john.smith\\r@acme.example"), whose second half is never seen.
    """
    window = _cap(text, _MAX_LINE)
    if len(text) > _MAX_LINE:
        gap = _WHITESPACE.match(text, len(window))
        if gap and not _LINE_BREAKS.isdisjoint(gap.group()):
            end = len(window)
            while end > 0 and not window[end - 1].isspace():
                end -= 1
            window = window[:end]
        end = len(window)
        while end > 0 and (window[end - 1].isdigit() or window[end - 1] in " \t\n\r+().-"):
            end -= 1
        window = window[:end].rstrip()
    return window


def _clean_lines(message: str) -> list[str]:
    """Non-blank lines of the first 1000-character window, whitespace collapsed."""
    window = _window(_prepare(message))
    return [c for raw in window.splitlines() if (c := _WHITESPACE.sub(" ", raw).strip())]


def _replace_detected(text: str) -> str:
    """Replace every `safety.redact` detector hit by `<EMAIL>`, `<PHONE>`, `<SECRET>`, ..."""
    out: list[str] = []
    pos = 0
    for start, end, kind in find_matches(text):
        out.append(text[pos:start])
        out.append(f"<{kind}>")
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _mask_credentials(line: str) -> str:
    """URLs become `<URL>`; values after secret-like keys and bearer/basic become `<SECRET>`."""
    text = _URL.sub("<URL>", line)
    text = _CREDENTIAL_REST.sub(lambda m: f"{m.group(1)}<SECRET>", text)
    text = _CREDENTIAL_VALUE.sub(lambda m: f"{m.group(1)}<SECRET>", text)
    return _BEARER.sub(lambda m: f"{m.group(1)} <SECRET>", text)


def _mask_base64(match: re.Match[str]) -> str:
    run = match.group()
    mixed = (
        any(c.isupper() for c in run)
        and any(c.islower() for c in run)
        and any(c.isdigit() for c in run)
    )
    return "<TOKEN>" if mixed else run


def _hex_run_mask(text: str, start: int, end: int) -> str | None:
    """The replacement for the hex/colon run `text[start:end]`, or None to keep it (R15).

    A run with fewer than 2 colons is kept; six 2-digit groups are a MAC. A run glued to a
    non-hex letter or `_` is an identifier ("std::bad_alloc", "Win32::OLE", "$1::uuid") unless
    it holds 3+ colons; otherwise "::" or 3+ colons make it an address. A single leading ":"
    before a hex digit is a `key:` separator ("ip:2001:db8::1") and stays outside the marker.
    Over-masks all-hex chains such as "A::B::C" and "12:34:56:789", which is accepted.
    """
    run = text[start:end]
    colons = run.count(":")
    if colons < 2:
        return None
    if _MAC_COLON.fullmatch(run):
        return "<MAC>"
    glued = (start > 0 and text[start - 1] in _GLUE) or (end < len(text) and text[end] in _GLUE)
    if colons < 3 and (glued or "::" not in run):
        return None
    return ":<IP>" if run[0] == ":" and run[1] != ":" else "<IP>"


def _mask_hex_runs(text: str) -> str:
    def sub(match: re.Match[str]) -> str:
        masked = _hex_run_mask(match.string, match.start(), match.end())
        return match.group() if masked is None else masked

    return _HEX_RUN.sub(sub, text)


def _address_spans(text: str, *, whole: bool = False) -> list[tuple[int, int]]:
    """Spans of the hex runs masked as an address (a leading `key:` colon left out).

    With `whole`, only runs shaped like a whole IPv6 or MAC address count: "::" or 5+ colons.
    Line breaks never remove a colon, so an address split by one keeps that shape, while
    "" joins of time-like line ends ("10:00:00" + "12:00:00", "rs:597:5" + "1: core") give
    3-4 colons.
    """
    spans: list[tuple[int, int]] = []
    for match in _HEX_RUN.finditer(text):
        masked = _hex_run_mask(text, match.start(), match.end())
        if masked is None:
            continue
        if whole and "::" not in match.group() and match.group().count(":") < 5:
            continue
        spans.append((match.start() + (1 if masked.startswith(":") else 0), match.end()))
    return spans


def _detected_spans(text: str, *, whole: bool = False) -> list[tuple[int, int]]:
    """Spans of every redact detector hit and of every hex run masked as an address."""
    hits = [(start, end) for start, end, _ in find_matches(text)]
    return hits + _address_spans(text, whole=whole)


def _covered(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    """`[start, end)` lies inside the union of `spans`."""
    pos = start
    for span_start, span_end in sorted(spans):
        if pos >= end:
            break
        if span_start > pos:
            return False
        pos = max(pos, span_end)
    return pos >= end


def _split_across_lines(lines: list[str], *, breaks: int, whole: bool = True) -> bool:
    """A value is split by one of the first `breaks` line breaks (ruling R17).

    Each line alone may look harmless ("login failed for john.smith" / "@acme.example"), so the
    lines are joined with nothing and with a space. A hit that starts before a break and ends
    after it is a split value when its part on the line before the break is not already
    covered by the hits on that line alone: "bob@acme.example" + "Traceback" glue into one
    longer email, but the line already masks all of its part. With `whole` (templates), an
    address-like run counts only in the shape of a whole address; samples pass False, so any
    run that would be masked counts (ruling R18(b)).
    """
    count = min(breaks, len(lines) - 1)
    if count < 1:
        return False
    alone: dict[int, list[tuple[int, int]]] = {}  # hits on each line by itself, as needed
    for glue in ("", " "):
        ends: list[int] = []  # where each examined break starts in the joined text
        pos = 0
        for line in lines[:count]:
            pos += len(line)
            ends.append(pos)
            pos += len(glue)
        for start, end in _detected_spans(glue.join(lines), whole=whole):
            i = bisect.bisect_right(ends, start)  # first break after the hit's start
            while i < count and end > ends[i] + len(glue):  # the hit crosses break i
                line_start = ends[i] - len(lines[i])
                if i not in alone:
                    alone[i] = _detected_spans(lines[i])
                if not _covered(alone[i], max(start, line_start) - line_start, len(lines[i])):
                    return True
                i += 1
    return False


def _case_changes(letters: str) -> int:
    return sum(1 for a, b in zip(letters, letters[1:], strict=False) if a.isupper() != b.isupper())


def _mask_word(word: str, *, sample: bool) -> str:
    min_digits = 6 if sample else 1
    min_id_length = 8 if sample else 4
    if _DIGITS_AND_JOINERS.fullmatch(word):
        digits = sum(c.isdigit() for c in word)
        return "<NUM>" if digits >= min_digits else word
    unit = _UNIT.fullmatch(word)
    if unit:
        return f"<NUM>{unit.group(2)}" if len(unit.group(1)) >= min_digits else word
    if _HEX_PREFIXED.fullmatch(word) or (_HEX.fullmatch(word) and any(c.isdigit() for c in word)):
        return "<HEX>"
    if any(prefix in word for prefix in _SECRET_PREFIXES):
        return "<TOKEN>"
    if any(c.isdigit() for c in word):
        has_letter = any(c.isalpha() for c in word)
        return "<ID>" if has_letter and len(word) >= min_id_length else word
    if len(word) >= 32:
        return "<TOKEN>"
    if len(word) >= 16:
        letters = "".join(c for c in word if c.isalpha())
        if letters.lower() != letters and letters.upper() != letters:
            if _case_changes(letters) > len(word) // 4:
                return "<TOKEN>"
    return word


def _mask_words(text: str, *, sample: bool) -> str:
    def sub(match: re.Match[str]) -> str:
        token = match.group()
        return token if token.startswith("<") else _mask_word(token, sample=sample)

    return (_SAMPLE_TOKENS if sample else _TEMPLATE_TOKENS).sub(sub, text)


def _mask_structured(text: str, *, sample: bool) -> str:
    """Tokens, UUIDs, MACs, timestamps, IP addresses, then word rules; markers stay intact."""
    text = _BASE64.sub(_mask_base64, text)
    text = _UUID.sub("<UUID>", text)
    text = _mask_hex_runs(text)  # before the MAC rules, so no address is split (R15)
    text = _MAC_GLUED.sub("<MAC>", _MAC.sub("<MAC>", text))
    if not sample:
        text = _TIMESTAMP.sub("<TS>", text)
    text = _DOTTED.sub("<NUM>" if sample else "<IP>", text)
    return _mask_words(text, sample=sample)


# A masked value right before a line break (" | " in a sample): its rest may be the start of
# the next line (ruling R18(a)). Lines are stripped, so the next one starts with a non-space.
_MARKER_AT_BREAK = re.compile(rf"(?:{_OWN_MARKER}|{_CASE_MARKER}) \| ")


def _has_residual_match(text: str) -> bool:
    """A redact detector hits the text, or would once markers are glued to their neighbours."""
    return bool(find_matches(text) or find_matches(_ANY_MARKER.sub("x", text)))


def template_of(message: str) -> str:
    """The error kind of a log line: identifiers and personal data replaced by markers."""
    lines = _clean_lines(message)
    if not lines:
        return UNPARSEABLE if _prepare(message).strip() else ""
    if _split_across_lines(lines, breaks=1):
        return UNPARSEABLE
    text = _replace_detected(_mask_credentials(lines[0]))
    text = _WHITESPACE.sub(" ", _mask_structured(text, sample=False)).strip()
    text = _cap(text, MAX_TEMPLATE)
    if not text or _has_residual_match(text):
        return UNPARSEABLE
    return text


def mask_sample(message: str, redactor: Redactor) -> str | None:
    """A short masked excerpt for display, or None when it cannot be made safe."""
    raw = _clean_lines(message)
    if not raw or _split_across_lines(raw, breaks=len(raw), whole=False):
        return None
    lines = [_mask_credentials(line) for line in raw]
    try:
        text = redactor.redact(" | ".join(lines))
    except RedactionError:
        return None
    text = _mask_structured(text, sample=True)
    if _MARKER_AT_BREAK.search(text):
        return None
    # A value split by a line break ("buyer1\\r@acme.example") is redacted per line only; if
    # the lines read as one value once the separators go, the sample is dropped. This runs
    # before the cap, which could cut off the half that makes the value detectable.
    if any(_has_residual_match(text.replace(" | ", glue)) for glue in ("", " ")):
        return None
    text = _cap(text, MAX_SAMPLE)
    if not text or _has_residual_match(text):
        return None
    return text
