"""Post-model output scrub: reports (never rewrites) leaks, new PII, mentions and links.

Violations: `leak:<KIND>` (a redacted original value reappears), `pii:<KIND>` (new email,
phone, secret or card), `mention`, `link:<host>` (http(s) URL whose host is neither an
allowed host nor a subdomain of one). Bare domains without a scheme are not links.
Writeback refuses to write anything with violations.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from firstline.safety.redact import classify, find_matches, normalize, normalized_views

_MENTION = re.compile(
    r"(?<![A-Za-z0-9_])@(?:here|channel|everyone)\b"
    r"|<!(?:here|channel|everyone)(?:\|[^>]*)?>"
    r"|<!subteam\^[^>]*>"
    r"|<@[UW][A-Za-z0-9]+(?:\|[^>]*)?>"
    r"|\[~[^\]\[]{0,200}\]",
    re.IGNORECASE,
)
_URL = re.compile(r"https?:[\\/]+[^\s<>\"'`)\]]*", re.IGNORECASE)
_PII_KINDS = frozenset({"EMAIL", "PHONE", "SECRET", "CARD"})


@dataclass(frozen=True)
class ScrubResult:
    text: str
    violations: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.violations


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _leaks(text: str, original: str, text_digits: str) -> bool:
    if original.casefold() in text.casefold():
        return True
    od = _digits(original)
    kind = classify(original)
    if len(od) < 8 or kind not in {"PHONE", "CARD"}:
        return False
    if od in text_digits:
        return True
    # National significant digits: the model may drop a country code.
    return kind == "PHONE" and od[-10:] in text_digits


def _host_allowed(host: str, allowed: frozenset[str]) -> bool:
    return any(host == a or host.endswith("." + a) for a in allowed)


def scrub(
    text: str, *, originals: frozenset[str], allowed_hosts: frozenset[str] = frozenset()
) -> ScrubResult:
    violations: list[str] = []
    a, b = normalized_views(text)
    for view in dict.fromkeys((text, a, b)):
        for v in _check(view, originals, allowed_hosts):
            if v not in violations:
                violations.append(v)
    return ScrubResult(text=text, violations=tuple(violations))


def _check(text: str, originals: frozenset[str], allowed_hosts: frozenset[str]) -> list[str]:
    violations: list[str] = []

    def add(v: str) -> None:
        if v not in violations:
            violations.append(v)

    text_digits = _digits(text)
    for original in sorted(originals):
        if original and _leaks(text, normalize(original), text_digits):
            add(f"leak:{classify(original)}")
    for _, _, kind in find_matches(text):
        if kind in _PII_KINDS:
            add(f"pii:{kind}")
    if _MENTION.search(text):
        add("mention")
    allowed = frozenset(h.lower() for h in allowed_hosts)
    for m in _URL.finditer(text):
        url = m.group()
        suspicious = "\\" in url
        url = re.sub(r"^(https?):[\\/]+", r"\1://", url.replace("\\", "/"), flags=re.IGNORECASE)
        try:
            parts = urlparse(url)
            host = (parts.hostname or "").lower()
            suspicious = suspicious or "@" in parts.netloc
        except ValueError:
            host = ""
        if not host:
            add("link:<invalid>")
        elif suspicious or not _host_allowed(host, allowed):
            add(f"link:{host}")
    return violations
