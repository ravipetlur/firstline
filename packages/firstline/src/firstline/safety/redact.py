"""Pre-model redaction of PII and secrets.

Text is redacted before any model call and scrubbed (see `scrub`) after it. Each match is
replaced by `<KIND_xxxxxx>` where `xxxxxx` is the first 6 hex chars of
HMAC-SHA256(secret, case_key + ":" + value): stable within a case, different across cases.
Placeholders never match any pattern, so `redact` is idempotent.

Detected kinds: EMAIL, PHONE, SECRET (sk-, gh[pousr]_, github_pat_, xoxb-/xoxp-, AKIA + 16,
JWTs), CARD (13-19 digits passing Luhn) and IP (IPv4).

How it works (ruling N): text is NFKC-normalised once; view A drops Unicode format (Cf)
characters, view B replaces each with a space, and an index map takes B positions to A.
Detectors run on A and B; B spans are mapped to A; overlapping spans are merged into their
union (named by the most sensitive kind: SECRET > CARD > EMAIL > PHONE > IP) and replaced by
position in A. Every recorded original is also swept literally (casefolded) out of the text,
so a glued copy of a value seen elsewhere is redacted too. Passes repeat to a fixpoint (at
most 8). Finally the output must have no detector match in either view and contain no
recorded original; otherwise `RedactionError` is raised (fail closed). `redact` therefore
returns normalised text with format characters removed.

Known limits (false negatives accepted, false positives preferred over leaks):
- Inputs over MAX_INPUT (200_000) characters, or whose NFKC form exceeds twice that, raise
  RedactionError, as does recording more than MAX_ORIGINALS (2_000) distinct values in one
  Redactor (one case). The literal sweep is an Aho-Corasick scan, linear in the text.
- Emails: any maximal run of word characters and ``.%+@-`` holding an "@" (not first) with a
  "." after it is redacted whole, so chained or glued addresses become one span and
  surrounding glued text is over-redacted. Addresses with characters outside that set are
  only partly covered.
- JWTs: in a run of ``[A-Za-z0-9._-]`` holding "eyJ", then ".eyJ", then "." plus more, the
  span from the first "eyJ" to the end of the run is redacted (a glued "x" stays visible).
- Phones: international numbers need a leading "+" (optionally followed by " " or "(")
  and 8-15 digits, with 1-2 character separators from " ()-" between groups; a longer run is cut at
  the last digit-group edge within 15 digits (taken whole if there is none). NANP numbers
  need separators (e.g. 415-555-0132, (415) 555-0132). Bare digit runs, local formats of
  other countries and extension-style numbers are missed.
- IPv4 only (no IPv6); dotted version strings with four numeric parts look like IPs.
- Secrets are recognised by well-known prefixes only; unprefixed tokens are not detected,
  and a prefixed secret glued to a preceding letter or digit is caught only when the same
  value was seen elsewhere (the literal sweep).
- Card numbers: a digit run that is not itself Luhn-valid is searched for every Luhn-valid
  13-19 digit window (aligned on digit groups when separators exist) and their union is
  redacted, so digits glued in front of a card widen the span. Long digit runs can yield
  false positives.
- Homoglyphs from other scripts (e.g. a Cyrillic "a") are not folded; encoded (base64,
  URL-escaped, spelled-out) PII is not found.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata
from re import Pattern

from firstline.case import Case

_SECRET = re.compile(
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{16,}"
    r"|(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{16,}"
    r"|(?<![A-Za-z0-9])xox[bp]-[A-Za-z0-9-]{8,}"
    r"|(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"
)
# Maximal character runs (a single character class with `+`: linear, no backtracking).
_EMAIL_RUN = re.compile(r"[\w.%+@-]+")
_JWT_RUN = re.compile(r"[A-Za-z0-9._-]+")
_CARD = re.compile(r"\d(?:[ -]?\d)*")  # maximal digit run; windows are Luhn-checked
_PHONE_INTL = re.compile(r"\+[ (]?\d+(?:[ ()-]{1,2}\d+)*")  # maximal run; cut at a digit-group edge
_PHONE_NANP = re.compile(
    r"(?<![\w.+-])(?:\+?1[ .-])?(?:\(\d{3}\)[ .-]?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\w-]|\.\d)"
)
_IP = re.compile(
    r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?!\d)(?!\.\d)"
)
_DIGIT_GROUP = re.compile(r"\d+")

# Merge priority: the most sensitive kind names a merged span.
_PRIORITY = {"SECRET": 5, "CARD": 4, "EMAIL": 3, "PHONE": 2, "IP": 1}
MAX_INPUT = 200_000
_MAX_NORMALISED = 2 * MAX_INPUT


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def normalize(text: str) -> str:
    """NFKC-normalise and drop Unicode format (Cf) characters, defeating look-alike evasion."""
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def normalized_views(text: str) -> tuple[str, str]:
    """(A, B): NFKC with format characters removed / replaced by a space."""
    a, b, _ = _views(unicodedata.normalize("NFKC", text))
    return a, b


def _views(nfkc: str) -> tuple[str, str, list[int]]:
    """(A, B, b2a) of NFKC text: b2a[i] is the A index of B index i (length len(B) + 1)."""
    a_chars: list[str] = []
    b_chars: list[str] = []
    b2a: list[int] = []
    for ch in nfkc:
        b2a.append(len(a_chars))
        if unicodedata.category(ch) == "Cf":
            b_chars.append(" ")
        else:
            a_chars.append(ch)
            b_chars.append(ch)
    b2a.append(len(a_chars))
    return "".join(a_chars), "".join(b_chars), b2a


_WINDOW_LENGTHS = (16, 15, 19, 14, 13, 18, 17)


def _card_spans(run: str, offset: int) -> list[tuple[int, int]]:
    """Luhn-valid 13-19 digit windows of a digit run, as (start, end) text spans.

    Window sums come from parity prefix sums, so each window is checked in O(1).
    """
    pos = [i for i, ch in enumerate(run) if ch.isdigit()]
    n = len(pos)
    if n < 13:
        return []
    digits = [int(run[i]) for i in pos]
    # p_even: sum where odd indices are doubled; p_odd: even indices doubled.
    p_even = [0] * (n + 1)
    p_odd = [0] * (n + 1)
    for q, d in enumerate(digits):
        dd = d * 2 - 9 if d >= 5 else d * 2
        p_even[q + 1] = p_even[q] + (d if q % 2 == 0 else dd)
        p_odd[q + 1] = p_odd[q] + (dd if q % 2 == 0 else d)

    def valid_starts(length: int) -> list[int]:
        # The window's last digit (index i + length - 1) is never doubled.
        return [
            i
            for i in range(n - length + 1)
            if (
                (p_even[i + length] - p_even[i])
                if (i + length) % 2 == 1
                else (p_odd[i + length] - p_odd[i])
            )
            % 10
            == 0
        ]

    if n <= 19 and _luhn_ok("".join(run[i] for i in pos)):
        return [(offset + pos[0], offset + pos[-1] + 1)]
    separated = n != len(run)
    group_start = [k == 0 or pos[k] != pos[k - 1] + 1 for k in range(n)]
    group_end = [k == n - 1 or pos[k + 1] != pos[k] + 1 for k in range(n)]
    # Every Luhn-valid window is returned; `_merge` unions overlaps, so a spurious window
    # in a glued prefix can never hide the real card behind it.
    spans: list[tuple[int, int]] = []
    for length in _WINDOW_LENGTHS:
        for i in valid_starts(length):
            j = i + length
            if separated and not (group_start[i] and group_end[j - 1]):
                continue
            spans.append((offset + pos[i], offset + pos[j - 1] + 1))
    return spans


def _phone_intl_span(m: re.Match[str]) -> tuple[int, int] | None:
    """Longest prefix of a "+digits" run ending at a digit-group edge with 8-15 digits.

    A run of more than 15 digits with no such edge is taken whole (over-redaction).
    """
    total = 0
    best = None
    for g in _DIGIT_GROUP.finditer(m.group()):
        total += len(g.group())
        if 8 <= total <= 15:
            best = m.start() + g.end()
    if best is not None:
        return m.start(), best
    return (m.start(), m.end()) if total > 15 else None


def _email_spans(text: str) -> list[tuple[int, int]]:
    """Whole runs of email characters that contain "x@...<dot>..." (chains become one span)."""
    spans: list[tuple[int, int]] = []
    for m in _EMAIL_RUN.finditer(text):
        run = m.group().rstrip(".-")
        at = run.find("@", 1)
        if at != -1 and run.rfind(".") > at:
            spans.append((m.start(), m.start() + len(run)))
    return spans


def _jwt_spans(text: str) -> list[tuple[int, int]]:
    """From the first "eyJ" to the end of a token run that holds "eyJ" ".eyJ" "." + more."""
    spans: list[tuple[int, int]] = []
    for m in _JWT_RUN.finditer(text):
        run = m.group()
        i = run.find("eyJ")
        if i == -1:
            continue
        j = run.find(".eyJ", i + 3)
        if j == -1:
            continue
        k = run.find(".", j + 4)
        if k != -1 and k < len(run) - 1:
            spans.append((m.start() + i, m.end()))
    return spans


# Regex detectors: (kind, pattern, needs_luhn). EMAIL and JWT use the run scanners above.
_DETECTORS: list[tuple[str, Pattern[str], bool]] = [
    ("SECRET", _SECRET, False),
    ("CARD", _CARD, True),
    ("PHONE", _PHONE_INTL, False),
    ("PHONE", _PHONE_NANP, False),
    ("IP", _IP, False),
]


def _candidates(text: str, kinds: frozenset[str] | None = None) -> list[tuple[int, int, str]]:
    """Every detector hit, possibly overlapping."""
    cands: list[tuple[int, int, str]] = []
    if kinds is None or "EMAIL" in kinds:
        cands.extend((a, b, "EMAIL") for a, b in _email_spans(text))
    if kinds is None or "SECRET" in kinds:
        cands.extend((a, b, "SECRET") for a, b in _jwt_spans(text))
    for kind, pattern, needs_luhn in _DETECTORS:
        if kinds is not None and kind not in kinds:
            continue
        for m in pattern.finditer(text):
            if needs_luhn:
                cands.extend((a, b, kind) for a, b in _card_spans(m.group(), m.start()))
            elif pattern is _PHONE_INTL:
                span = _phone_intl_span(m)
                if span is not None:
                    cands.append((span[0], span[1], kind))
            else:
                cands.append((m.start(), m.end(), kind))
    return cands


def _merge(cands: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Union of overlapping spans, named by the most sensitive kind; sorted, disjoint."""
    merged: list[tuple[int, int, str]] = []
    for start, end, kind in sorted(cands):
        if start >= end:
            continue
        if merged and start < merged[-1][1]:
            s0, e0, k0 = merged[-1]
            k = kind if _PRIORITY[kind] > _PRIORITY[k0] else k0
            merged[-1] = (s0, max(e0, end), k)
        else:
            merged.append((start, end, kind))
    return merged


def find_matches(text: str, kinds: frozenset[str] | None = None) -> list[tuple[int, int, str]]:
    """Disjoint (start, end, kind) matches on `text` as given; overlapping hits are merged."""
    return _merge(_candidates(text, kinds))


def classify(value: str) -> str:
    """Kind of a previously redacted value (best effort; 'VALUE' if unrecognised)."""
    found = find_matches(value)
    return found[0][2] if found else "VALUE"


_MAX_PASSES = 8
MAX_ORIGINALS = 2_000


class _Matcher:
    """Aho-Corasick automaton over casefolded originals; one linear scan per text.

    Each node keeps only the longest original ending there (own or via its suffix link):
    every shorter match ending at the same position lies inside it, so the union of
    reported spans covers every occurrence while output stays O(len(text)).
    """

    def __init__(self, words: dict[str, str]) -> None:
        goto: list[dict[str, int]] = [{}]
        best = [0]
        kind: list[str] = [""]
        for word, k in words.items():
            node = 0
            for ch in word:
                nxt = goto[node].get(ch)
                if nxt is None:
                    nxt = len(goto)
                    goto[node][ch] = nxt
                    goto.append({})
                    best.append(0)
                    kind.append("")
                node = nxt
            if len(word) > best[node]:
                best[node], kind[node] = len(word), k
        fail = [0] * len(goto)
        queue = list(goto[0].values())
        for u in queue:  # BFS: the list grows while iterating
            for ch, v in goto[u].items():
                f = fail[u]
                while f and ch not in goto[f]:
                    f = fail[f]
                fv = goto[f].get(ch, 0) if u else 0
                fail[v] = fv if fv != v else 0
                if best[fail[v]] > best[v]:
                    best[v], kind[v] = best[fail[v]], kind[fail[v]]
                queue.append(v)
        self._goto, self._fail, self._best, self._kind = goto, fail, best, kind

    def hits(self, text: str) -> list[tuple[int, int, str]]:
        goto, fail, best, kind = self._goto, self._fail, self._best, self._kind
        out: list[tuple[int, int, str]] = []
        node = 0
        for j, ch in enumerate(text):
            while node and ch not in goto[node]:
                node = fail[node]
            node = goto[node].get(ch, 0)
            if best[node]:
                out.append((j + 1 - best[node], j + 1, kind[node]))
        return out


class RedactionError(Exception):
    """Redaction could not be completed safely; permanent failure, make no model call."""


class Redactor:
    def __init__(self, case_key: str, secret: bytes) -> None:
        if not secret:
            raise ValueError("secret must not be empty")
        self._case_key = case_key
        self._secret = secret
        self._kinds: dict[str, str] = {}  # original value -> kind
        self._matcher: _Matcher | None = None

    @property
    def originals(self) -> frozenset[str]:
        return frozenset(self._kinds)

    def _placeholder(self, kind: str, value: str) -> str:
        mac = hmac.new(self._secret, f"{self._case_key}:{value}".encode(), hashlib.sha256)
        return f"<{kind}_{mac.hexdigest()[:6]}>"

    def _record(self, value: str, kind: str) -> None:
        if value and value not in self._kinds:
            if len(self._kinds) >= MAX_ORIGINALS:
                raise RedactionError("too many distinct redacted values for one case")
            self._kinds[value] = kind
            self._matcher = None

    def _original_hits(self, folded: str) -> list[tuple[int, int, str]]:
        """Occurrences of recorded originals (casefolded) in `folded`, in linear time."""
        if not self._kinds:
            return []
        if self._matcher is None:
            self._matcher = _Matcher({v.casefold(): k for v, k in self._kinds.items()})
        return self._matcher.hits(folded)

    def _pass(self, text: str) -> tuple[str, bool]:
        """One detection pass over the A and B views; returns (new A text, changed)."""
        nfkc = unicodedata.normalize("NFKC", text)
        if len(nfkc) > _MAX_NORMALISED:
            raise RedactionError("normalised input too long")
        a, b, b2a = _views(nfkc)
        cands = _candidates(a)
        if b != a:
            for start, end, kind in _candidates(b):
                cands.append((b2a[start], b2a[end], kind))
        for start, end, kind in cands:
            self._record(a[start:end], kind)
        folded = a.casefold()
        if len(folded) != len(a):
            folded = a  # casefold changed length: positions would not map; exact match only
        cands.extend(self._original_hits(folded))
        spans = _merge(cands)
        if not spans:
            return a, False
        out: list[str] = []
        pos = 0
        for start, end, kind in spans:
            value = a[start:end]
            self._record(value, kind)
            out.append(a[pos:start])
            out.append(self._placeholder(kind, value))
            pos = end
        out.append(a[pos:])
        return "".join(out), True

    def redact(self, text: str) -> str:
        """Redact on the A (Cf removed) and B (Cf as space) views, position-mapped, to a fixpoint.

        Raises RedactionError (fail closed) when the input exceeds MAX_INPUT characters or
        when, after the passes, a detector still matches or a recorded original is still
        present; callers must treat that as a permanent failure and make no model call.
        """
        if len(text) > MAX_INPUT:
            raise RedactionError("input too long")
        out = text
        for _ in range(_MAX_PASSES):
            out, changed = self._pass(out)
            if not changed:
                break
        self._check_invariant(out)
        return out

    def _check_invariant(self, out: str) -> None:
        a, b = normalized_views(out)
        if _candidates(a) or _candidates(b):
            raise RedactionError("matches remain after redaction passes")
        if self._original_hits(a.casefold()):
            raise RedactionError("a redacted value is still present")

    def redact_case(self, case: Case) -> Case:
        """A redacted copy; keys, ids and the input case are left untouched."""
        return case.model_copy(
            update={
                "title": self.redact(case.title),
                "body": self.redact(case.body),
                "fields": {k: self.redact(v) for k, v in case.fields.items()},
                "comments": [
                    c.model_copy(update={"body": self.redact(c.body)}) for c in case.comments
                ],
            }
        )
