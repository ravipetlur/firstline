"""The code-file helpers live in `firstline.safety`; the old modules re-export them."""

from __future__ import annotations

import pytest

from firstline.connectors.code import paths as old_paths
from firstline.connectors.code import text as old_text
from firstline.ports.code import InvalidRequestError
from firstline.safety import paths as new_paths
from firstline.safety import textfile
from firstline.safety.regexcheck import check_regex


@pytest.mark.parametrize(
    "name",
    ["DENY_SEGMENTS", "normalize_path", "validate_glob", "glob_match", "is_denied", "is_included"],
)
def test_old_names_are_the_new_objects(name: str) -> None:
    assert getattr(old_paths, name) is getattr(new_paths, name)


@pytest.mark.parametrize("name", ["is_binary", "decode", "split_lines"])
def test_old_text_names_are_the_new_objects(name: str) -> None:
    assert getattr(old_text, name) is getattr(textfile, name)


def test_guarded_keeps_its_regex_alias() -> None:
    from firstline.connectors.code import guarded

    assert guarded._check_regex is check_regex  # pyright: ignore[reportPrivateUsage]


def test_check_regex_refuses_costly_repeat() -> None:
    with pytest.raises(InvalidRequestError):
        check_regex("a{1000000}")
    check_regex("a{2,5}")
