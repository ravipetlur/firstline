from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from firstline.connectors.code.catalog import FixRepoSpec, RepoCatalog

GOOD: dict[str, Any] = {
    "github": "acme-org/web-app",
    "fork": "firstline-bot/web-app",
    "image": "registry.example.com/ci/web:1",
    "test_command": ["pytest", "-q"],
}


def make(**over: Any) -> FixRepoSpec:
    return FixRepoSpec.model_validate({**GOOD, **over})


def test_defaults() -> None:
    spec = make()
    assert spec.paths == ("**",)
    assert spec.allow_manifests is False
    assert spec.daily_pr_cap == 3
    assert spec.test_command == ("pytest", "-q")


@pytest.mark.parametrize(
    "over",
    [
        {"github": "no-slash"},
        {"github": "a/.."},
        {"fork": "bad owner/x"},
        {"fork": "acme-org/web-app"},
        {"image": "has space"},
        {"image": "-evil"},
        {"image": ""},
        {"test_command": []},
        {"test_command": ["pytest", ""]},
        {"test_command": ["py\x00test"]},
        {"daily_pr_cap": 0},
        {"daily_pr_cap": 51},
        {"extra_field": 1},
    ],
)
def test_fix_repo_spec_validation(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make(**over)


def test_repo_spec_carries_fix_block() -> None:
    cat = RepoCatalog.model_validate(
        {
            "repos": [
                {"name": "web", "url": "https://git.example.com/t/web.git", "fix": GOOD},
                {"name": "api", "url": "https://git.example.com/t/api.git"},
            ]
        }
    )
    assert cat.get("web").fix is not None
    assert cat.get("api").fix is None
