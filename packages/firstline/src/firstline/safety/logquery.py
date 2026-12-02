"""Injection-safe templating for operator-defined named log queries.

Pure module: it imports nothing from `firstline`. Templates are written by the operator;
only values for declared placeholders vary, and every value must pass an ASCII allowlist
that excludes every quote, escape, bracket and operator character of the query languages.
"""

import copy
import re
from collections.abc import Mapping
from typing import Any, cast

VALUE_RE = re.compile(r"[A-Za-z0-9 _.:/@+=,-]+")
TENANT = "tenant"
FORBIDDEN_JSON_KEYS = frozenset(
    {
        "query_string",
        "simple_query_string",
        "regexp",
        "wildcard",
        "intervals",
        "script",
        "script_score",
        "runtime_mappings",
    }
)

_NAME = r"[a-z][a-z0-9_]{0,63}"
_QUOTED_PLACEHOLDER_RE = re.compile(r'"\$\{(' + _NAME + r')\}"')
_WHOLE_PLACEHOLDER_RE = re.compile(r"\$\{(" + _NAME + r")\}")
_MAX_RENDERED_LENGTH = 256
_MAX_TENANT_LENGTH = 128
_BAD_TEXT_PLACEHOLDER = 'placeholders must be the whole content of a quoted string: "${name}"'
_BAD_BACKTICK = (
    "a backtick string may not hold a placeholder, nor a double quote in a template with"
    " placeholders"
)


def check_value(value: str, *, max_length: int, what: str) -> str:
    """Return `value` if it is 1..max_length ASCII allowlisted characters, else raise."""
    if not 1 <= len(value) <= max_length or VALUE_RE.fullmatch(value) is None:
        raise ValueError(
            f"{what}: value must be 1-{max_length} characters from the allowlist "
            "[A-Za-z0-9 _.:/@+=,-]"
        )
    return value


def text_placeholders(template: str) -> set[str]:
    """Names used in a text template.

    Every `${` must sit inside a double-quoted string literal (a backslash escapes the next
    character) whose entire content is exactly `${name}`. The scan must see the literals the
    way LogQL and Datadog do, because `render_text` substitutes every `"${name}"`:

    - outside a literal a backslash escapes the next character too, so `\\"` (Datadog's escaped
      quote) never opens a literal;
    - a backtick string (LogQL's raw string) is skipped whole and may not hold a placeholder;
      in a template with placeholders it may not hold a `"` either, since Datadog reads that
      `"` as a quote while LogQL does not;
    - every `${` in the template must be one of the accepted placeholders (none hides behind
      a backslash).
    """
    names: set[str] = set()
    used = 0
    has_placeholders = "${" in template
    i, n = 0, len(template)
    while i < n:
        char = template[i]
        if char == "\\":
            i += 2
        elif char == "`":
            j = template.find("`", i + 1)
            j = n if j < 0 else j
            raw = template[i + 1 : j]
            if "${" in raw or (has_placeholders and '"' in raw):
                raise ValueError(_BAD_BACKTICK)
            i = j + 1
        elif char == '"':
            j = i + 1
            while j < n and template[j] != '"':
                j += 2 if template[j] == "\\" else 1
            content = template[i + 1 : j]
            if "${" in content:
                match = _WHOLE_PLACEHOLDER_RE.fullmatch(content)
                if match is None or j >= n:
                    raise ValueError(_BAD_TEXT_PLACEHOLDER)
                names.add(match.group(1))
                used += 1
            i = j + 1
        elif template.startswith("${", i):
            raise ValueError(_BAD_TEXT_PLACEHOLDER)
        else:
            i += 1
    if template.count("${") != used:
        raise ValueError(_BAD_TEXT_PLACEHOLDER)
    return names


def json_placeholders(template: object) -> set[str]:
    """Names used as whole string values in a JSON template."""
    names: set[str] = set()
    _walk_json(template, names, forbidden=False)
    return names


def _walk_json(node: object, names: set[str], *, forbidden: bool) -> None:
    if isinstance(node, str):
        if "${" not in node:
            return
        match = _WHOLE_PLACEHOLDER_RE.fullmatch(node)
        if match is None:
            raise ValueError("placeholders must be a whole string value, never part of one")
        if forbidden:
            raise ValueError("placeholders are not allowed under free-text query keys")
        names.add(match.group(1))
    elif isinstance(node, dict):
        for key, child in cast("dict[str, object]", node).items():
            if "${" in str(key):
                raise ValueError("placeholders are not allowed in keys")
            _walk_json(child, names, forbidden=forbidden or key in FORBIDDEN_JSON_KEYS)
    elif isinstance(node, list):
        for child in cast("list[object]", node):
            _walk_json(child, names, forbidden=forbidden)


def _checked(name: str, values: Mapping[str, str | int], tenant: str | None) -> str | int:
    if name == TENANT:
        if tenant is None:
            raise ValueError("template needs a tenant but none was given")
        return check_value(tenant, max_length=_MAX_TENANT_LENGTH, what="tenant")
    if name not in values:
        raise ValueError(f"no value for placeholder {name!r}")
    value = values[name]
    if isinstance(value, bool) or not isinstance(value, (str, int)):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ValueError(f"argument {name!r}: must be a string or integer")
    if isinstance(value, str):
        check_value(value, max_length=_MAX_RENDERED_LENGTH, what=f"argument {name!r}")
    return value


def _reject_tenant_value(values: Mapping[str, str | int]) -> None:
    if TENANT in values:
        raise ValueError("'tenant' is reserved and cannot be supplied as an argument")


def render_text(
    template: str, values: Mapping[str, str | int], *, tenant: str | None = None
) -> str:
    """Replace each quoted `"${name}"` with a quoted, escaped, re-checked value."""
    _reject_tenant_value(values)
    text_placeholders(template)

    def substitute(match: re.Match[str]) -> str:
        value = str(_checked(match.group(1), values, tenant))
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    return _QUOTED_PLACEHOLDER_RE.sub(substitute, template)


def render_json(
    template: object, values: Mapping[str, str | int], *, tenant: str | None = None
) -> object:
    """Deep copy of `template` with whole-value placeholders replaced by typed values."""
    _reject_tenant_value(values)
    json_placeholders(template)

    def build(node: Any) -> Any:
        if isinstance(node, str):
            match = _WHOLE_PLACEHOLDER_RE.fullmatch(node)
            return _checked(match.group(1), values, tenant) if match else node
        if isinstance(node, dict):
            return {key: build(child) for key, child in node.items()}  # pyright: ignore[reportUnknownVariableType]
        if isinstance(node, list):
            return [build(child) for child in node]  # pyright: ignore[reportUnknownVariableType]
        return copy.deepcopy(node)

    return build(template)
