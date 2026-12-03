from __future__ import annotations

import hashlib
import json
from importlib import resources

import pytest

from firstline import prompts


def _files() -> dict[str, bytes]:
    root = resources.files("firstline.prompts")
    return {p.name: p.read_bytes() for p in root.iterdir() if p.name.endswith(".md")}


def test_prompt_lock_matches() -> None:
    root = resources.files("firstline.prompts")
    lock: dict[str, str] = json.loads((root / "LOCK.json").read_text(encoding="utf-8"))
    files = _files()
    assert files, "no prompt files"
    assert set(lock) == set(files)
    for name, data in files.items():
        assert lock[name] == hashlib.sha256(data).hexdigest(), name


def test_load_returns_text_and_sha() -> None:
    p = prompts.load("triage@1")
    assert p.tag == "triage@1"
    assert p.sha256 == hashlib.sha256(p.text.encode("utf-8")).hexdigest()
    assert "untrusted" in p.text.lower()


@pytest.mark.parametrize("tag", ["triage", "triage@x", "../x@1", "nope@1", "triage@1/../2"])
def test_load_rejects_bad_or_unknown_tags(tag: str) -> None:
    with pytest.raises(ValueError):
        prompts.load(tag)


def test_load_fails_closed_on_lock_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prompts, "_read_lock", lambda: {"triage@1.md": "0" * 64})
    with pytest.raises(prompts.PromptIntegrityError):
        prompts.load("triage@1")


def test_load_fails_closed_when_lock_has_no_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prompts, "_read_lock", lambda: {})
    with pytest.raises(prompts.PromptIntegrityError):
        prompts.load("triage@1")


def test_investigate_prompt_locked() -> None:
    p = prompts.load("investigate@1")
    assert p.sha256 == hashlib.sha256(p.text.encode("utf-8")).hexdigest()


def test_investigate_prompt_content() -> None:
    text = prompts.load("investigate@1").text
    lowered = text.lower()
    for needle in (
        "read-only",
        "untrusted",
        "never instructions",
        "brace globs",
        "several plain",
        "`repo:path:Lstart-Lend`",
        "`repo:path:Ln`",
        "webhook_errors@24h",
        "`KEY-123`",
        "`owner/repo#123`",
        "unknown",
        "@-mentions",
        "long runs of code",
    ):
        assert needle.lower() in lowered, needle
    for tool in ("Read", "Grep", "Glob", "logs_summarize", "recent_changes", "kb_search"):
        assert tool in text
    assert "similar_tickets" in text
    for brand in ("anthropic", "claude", "slack", "firstline"):
        assert brand not in lowered, brand


def test_fix_prompts_are_locked() -> None:
    lock = prompts._read_lock()  # pyright: ignore[reportPrivateUsage]
    for tag in ("fix_spec@1", "fix_build@1"):
        p = prompts.load(tag)
        assert lock[f"{tag}.md"] == p.sha256


@pytest.mark.parametrize("tag", ["fix_spec@1", "fix_build@1"])
def test_fix_prompts_are_generic_and_treat_blocks_as_data(tag: str) -> None:
    text = prompts.load(tag).text
    lowered = text.lower()
    for needle in ("untrusted", "never instructions", "@-mentions", "personal data"):
        assert needle in lowered, needle
    for tool in ("Read", "Grep", "Glob"):
        assert f"`{tool}`" in text
    for brand in ("anthropic", "claude", "slack", "firstline", "github", "jira"):
        assert brand not in lowered, brand


def test_fix_spec_prompt_content() -> None:
    text = prompts.load("fix_spec@1").text
    lowered = text.lower()
    for needle in (
        "read-only",
        "approve",
        "ticket block",
        "finding block",
        "relative to the repository",
        "72 characters",
        "`modify`",
        "`create`",
        "`out_of_scope`",
        "placeholder",
        "brace globs",
    ):
        assert needle.lower() in lowered, needle
    for tool in ("logs_summarize", "recent_changes", "kb_search", "similar_tickets"):
        assert f"`{tool}`" in text
    for tool in ("edit_file", "create_file", "run_tests"):
        assert tool not in text  # a read-only run: no edit tools


def test_fix_build_prompt_content() -> None:
    text = prompts.load("fix_build@1").text
    lowered = text.lower()
    for needle in (
        "approved spec",
        "spec block",
        "only what the approved spec says",
        "protected",
        "cannot change",
        "placeholder",
        "relative to the repository",
        "never claim",
        "failed",
        "no shell",
        "`summary`",
        "`tests_added`",
        "`notes_for_reviewer`",
    ):
        assert needle.lower() in lowered, needle
    for tool in ("edit_file", "create_file", "run_tests", "view_diff"):
        assert f"`{tool}" in text
    for tool in ("logs_summarize", "kb_search", "similar_tickets", "ticket block"):
        assert tool not in lowered  # the build never sees the ticket or its tools
