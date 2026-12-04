"""Guard for regex queries: refuse a pattern whose compile could be costly."""

from __future__ import annotations

import re
import string
import unicodedata

from firstline.ports.code import InvalidRequestError

# Regex queries: `regex.compile` expands counted repeats eagerly (see `check_regex`).
_MAX_COUNTED_REPEATS = 2
_MAX_REPEAT_BOUND = 100
_MAX_REPEAT_PRODUCT = 1000
_REPEAT_BODY = re.compile(r"[0-9,\s]*")
_FLAG_CHARS = frozenset(string.ascii_letters + string.digits + "+-")
_HEX_ESCAPE_DIGITS = {"x": 2, "u": 4, "U": 8}
_OCTAL = frozenset("01234567")


def check_regex(query: str) -> None:
    """Refuse a regex whose compile could be costly, or that is not simple regex.

    `regex.compile` expands a counted repeat eagerly while holding the GIL, outside any
    deadline (`a{1000000}` takes ~300 MB; `(?:x{9999}){9999}` never finishes). The check is
    conservative rather than a second parser, so it cannot disagree with `regex` in the
    unsafe direction:

    - Character classes are not tracked. Every unescaped `{...}` anywhere counts (inside a
      class it is a literal, and refusing it is fine). One holding only digits, commas and
      whitespace is a counted repeat: at most `_MAX_COUNTED_REPEATS` per query, every
      number at most `_MAX_REPEAT_BOUND` (whitespace dropped, so `{1 01}` is 101). Any
      other brace group is refused (fuzzy constraints such as `{e<=1}` included), except
      the name of `\\p{..}`, `\\P{..}` or `\\N{..}`; so is an unbalanced `{`.
    - A brace after an odd number of backslashes is a literal (escapes pair up).
    - `(?#...)` comments are refused, as is any inline flag group that names `x`
      (verbose: whitespace inside braces is then ignored) or `V` (`(?V0)`, `(?V1)`).
    - Matching masks replacements with NULs, so an escape naming NUL is refused.
    """
    repeats = 0
    product = 1
    i = 0
    while i < len(query):
        ch = query[i]
        body: str | None = None
        if ch == "\\":
            i, body = _skip_escape(query, i)
        elif ch == "(" and query.startswith("?", i + 1):
            _check_group_flags(query, i + 2)
            i += 2
        elif ch == "{":
            close = query.find("}", i + 1)
            if close == -1:
                raise _unbalanced_brace()
            body = query[i + 1 : close]
            if not _REPEAT_BODY.fullmatch(body):
                raise InvalidRequestError(
                    "a regex brace must hold a counted repeat such as {2,5}, or name a "
                    "property or character after \\p, \\P or \\N (fuzzy matching and "
                    "other brace syntax are not supported; escape a literal brace as \\{)"
                )
            i = close + 1
        else:
            i += 1
        if body is not None:
            repeats += 1
            numbers = [int(n) for n in "".join(body.split()).split(",") if n]
            product *= max(numbers, default=1) or 1  # nesting is not tracked: multiply all
            if (
                repeats > _MAX_COUNTED_REPEATS
                or any(n > _MAX_REPEAT_BOUND for n in numbers)
                or product > _MAX_REPEAT_PRODUCT
            ):
                raise InvalidRequestError(
                    f"counted repeats are limited: at most {_MAX_COUNTED_REPEATS} per "
                    f"query, each bound at most {_MAX_REPEAT_BOUND}, "
                    f"their product at most {_MAX_REPEAT_PRODUCT}"
                )


def _check_group_flags(query: str, start: int) -> None:
    """Refuse `(?#` comments and flag groups such as `(?x)`, `(?ix:`, `(?V1)` at `start`."""
    if query.startswith("#", start):
        raise InvalidRequestError("regex comments (?#...) are not supported")
    end = start
    while end < len(query) and query[end] in _FLAG_CHARS:
        end += 1
    flags = query[start:end]
    if query[end : end + 1] in (")", ":") and ("x" in flags or "V" in flags):
        raise InvalidRequestError(
            "inline verbose (?x) and version (?V0)/(?V1) flags are not supported"
        )


def _unbalanced_brace() -> InvalidRequestError:
    return InvalidRequestError("unbalanced brace in regex; escape a literal one as \\{")


def _skip_escape(query: str, i: int) -> tuple[int, str | None]:
    """The index after the escape at `query[i]`, and a counted-repeat body it holds.

    Refuses an escape that names NUL. `\\p{..}`, `\\P{..}` and `\\N{..}` take their braces
    along (a name, no quantifier), except that `regex` reads a brace body of digits and
    commas (`\\p{1,2}`) as the letter plus a counted repeat: that body is returned.
    """
    kind = query[i + 1 : i + 2]
    if kind in ("p", "P", "N") and query.startswith("{", i + 2):
        close = query.find("}", i + 3)
        if close == -1:
            raise _unbalanced_brace()
        inner = query[i + 3 : close]
        if _REPEAT_BODY.fullmatch(inner):
            return close + 1, inner
        if "{" in inner:  # no property or character name holds a brace
            raise InvalidRequestError("a brace inside \\p{..}, \\P{..} or \\N{..} is not supported")
        if kind == "N" and _char_named(inner) == "\0":
            raise _names_nul()
        return close + 1, None
    value: int | None = None
    if kind in _HEX_ESCAPE_DIGITS:
        width = _HEX_ESCAPE_DIGITS[kind]
        digits = query[i + 2 : i + 2 + width]
        if len(digits) == width and all(d in string.hexdigits for d in digits):
            value = int(digits, 16)
    elif kind == "0":  # `\0` and up to two more octal digits
        octal = "0"
        for d in query[i + 2 : i + 4]:
            if d not in _OCTAL:
                break
            octal += d
        value = int(octal, 8)
    if value == 0:
        raise _names_nul()
    return i + 2, None


def _char_named(name: str) -> str | None:
    try:
        return unicodedata.lookup(name)
    except KeyError:
        return None


def _names_nul() -> InvalidRequestError:
    return InvalidRequestError("regex must not name NUL (\\0, \\x00, \\u0000, \\N{NULL}, ...)")
