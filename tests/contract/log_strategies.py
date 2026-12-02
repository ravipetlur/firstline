"""Hypothesis strategies for synthetic log lines that embed sensitive values.

`log_lines_with_sensitive` yields a line plus the sensitive chunks it contains, so a property
test can assert that none of them survives masking (Task 3 `logmask`, Task 5 end to end).
Chunks may be glued to their neighbours (the separator can be empty).
"""

from __future__ import annotations

import string

from hypothesis import strategies as st

ALNUM = string.ascii_letters + string.digits
BASE64 = ALNUM + "+/"
SEPARATORS = [
    "",
    ".",
    " ",
    ",",
    ";",
    ":",
    "(",
    ")",
    "[",
    "]",
    "{",
    "}",
    "'",
    '"',
    "=",
    "/",
    "|",
    "\t",
]

VOCABULARY = [
    "payment",
    "declined",
    "order",
    "timeout",
    "connection",
    "refused",
    "retry",
    "user",
    "failed",
    "error",
    "worker",
    "cache",
    "miss",
    "upstream",
    "reset",
    "by",
    "peer",
    "calling",
    "NullPointerException",
    "OrderService",
]

words = st.sampled_from(VOCABULARY)
emails = st.from_regex(r"[a-z0-9._-]{1,12}@[a-z0-9-]{1,10}\.(example|test|com)", fullmatch=True)
encoded_emails = emails.map(lambda e: e.replace("@", "%40"))
ipv4s = st.ip_addresses(v=4).map(str)
# Short IPv6 forms (two colons: "::1", "100::", "a::b") glued to a word read exactly like an
# identifier scope ("payment::1", "Vec::new"), which masking keeps (rulings R14, R15). They are
# kept in the strategy but always set off by a non-empty separator that is not a word
# character. "::" alone carries nothing and is left out.
_BOUNDARIES = [sep for sep in SEPARATORS if sep]
_hex_groups = st.sampled_from(["", "0", "1", "b", "fe80", "beef"]) | st.integers(0, 0xFFFF).map(
    "{:x}".format
)
_ipv6_addresses = st.one_of(
    st.ip_addresses(v=6).map(lambda a: a.compressed),
    st.builds(lambda left, right: f"{left}::{right}", _hex_groups, _hex_groups),  # short forms
).filter(lambda s: s != "::")


def _set_off_short(address: str, left: str, right: str) -> tuple[str, list[str]]:
    if address.count(":") <= 2:
        return f"{left}{address}{right}", [address]
    return address, [address]


ipv6s = st.builds(
    _set_off_short, _ipv6_addresses, st.sampled_from(_BOUNDARIES), st.sampled_from(_BOUNDARIES)
)
macs = st.tuples(
    st.lists(st.integers(0, 255), min_size=6, max_size=6),
    st.sampled_from([":", "-"]),
    st.booleans(),
).map(lambda t: t[1].join(f"{b:02X}" if t[2] else f"{b:02x}" for b in t[0]))


def _has_upper_lower_digit(text: str) -> bool:
    return (
        any(c.isupper() for c in text)
        and any(c.islower() for c in text)
        and any(c.isdigit() for c in text)
    )


def _random_looking(letters: str) -> bool:
    """Mixed-case letters with enough case changes to look like a random token."""
    changes = sum(
        1 for a, b in zip(letters, letters[1:], strict=False) if a.isupper() != b.isupper()
    )
    return len(letters) >= 32 or changes > len(letters) // 4


base64_tokens = st.builds(
    lambda body, pad: body + pad,
    st.text(alphabet=BASE64, min_size=20, max_size=40).filter(_has_upper_lower_digit),
    st.sampled_from(["", "=", "=="]),
)
# Letters only, mixed case, 16-34 chars; the filter drops words with a single case switch
# ("aaaaaaaaaaaaaaaaB"), which are not distinguishable from an identifier.
bracketed_letters = (
    st.text(alphabet=string.ascii_letters, min_size=16, max_size=34)
    .filter(lambda s: s.lower() != s and s.upper() != s and _random_looking(s))
    .map(lambda s: f"<{s}>")
)
tokens = st.one_of(
    st.text(alphabet=ALNUM, min_size=16, max_size=40).map(lambda s: "sk-" + s),
    st.text(alphabet=ALNUM, min_size=36, max_size=36).map(lambda s: "ghp_" + s),
    st.text(alphabet=ALNUM, min_size=16, max_size=40).filter(
        lambda s: any(c.isdigit() for c in s) and any(c.isalpha() for c in s)
    ),
    base64_tokens,
    bracketed_letters,
)
_passwords = st.text(alphabet=ALNUM, min_size=10, max_size=20)
_url_with_password = st.builds(
    lambda scheme, user, password, host: (
        f"{scheme}://{user}:{password}@{host}.example:5432/db",
        password,
    ),
    st.sampled_from(["postgres", "redis", "mongodb+srv", "amqp", "https"]),
    st.sampled_from(["app", "svc", ""]),
    _passwords,
    st.sampled_from(["db", "cache", "queue"]),
)
sensitive_chunks = st.one_of(emails, encoded_emails, ipv4s, macs, tokens)
separators = st.sampled_from(SEPARATORS)


@st.composite
def log_lines_with_sensitive(draw: st.DrawFn) -> tuple[str, list[str]]:
    """(line, sensitive chunks it contains); chunks may be glued (empty separator)."""
    items = draw(
        st.lists(
            st.one_of(
                words.map(lambda w: (w, [])),
                sensitive_chunks.map(lambda c: (c, [c])),
                ipv6s,
                _url_with_password.map(lambda t: (t[0], [t[1]])),
            ),
            min_size=1,
            max_size=12,
        )
    )
    seps = draw(st.lists(separators, min_size=len(items), max_size=len(items)))
    line = "".join(sep + text for sep, (text, _) in zip(seps, items, strict=True))
    sensitive = [value for _, found in items for value in found]
    return line, sensitive
