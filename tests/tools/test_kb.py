from __future__ import annotations

import os
from pathlib import Path

import pytest

from firstline.tools.kb import MarkdownKB

EXAMPLE_KB = Path(__file__).parents[2] / "context-packs" / "example-saas" / "kb"


def write(root: Path, name: str, text: str) -> None:
    (root / name).write_text(text, encoding="utf-8")


def test_kb_search_ranks_by_overlap(tmp_path: Path) -> None:
    write(tmp_path, "a.md", "# Webhook retries\n\nFailed webhook deliveries are retried.\n")
    write(tmp_path, "b.md", "# Password reset\n\nReset your password from the login page.\n")
    write(tmp_path, "c.md", "# Rate limits\n\nRequests are limited per minute.\n")
    hits = MarkdownKB(tmp_path).search("I cannot reset my password", k=2)
    assert [h.path for h in hits][0] == "b.md"
    assert hits[0].title == "Password reset"
    assert [h.path for h in hits] == ["b.md"]  # no other article shares a query word
    assert len(hits[0].snippet) <= 240


def test_kb_ties_break_by_path_and_k_limits(tmp_path: Path) -> None:
    write(tmp_path, "z.md", "# Zed\n\nexport data\n")
    write(tmp_path, "a.md", "# Aye\n\nexport data\n")
    hits = MarkdownKB(tmp_path).search("export", k=1)
    assert [h.path for h in hits] == ["a.md"]


def test_kb_snippet_is_capped(tmp_path: Path) -> None:
    write(tmp_path, "a.md", "# Long\n\n" + "export " * 200)
    assert len(MarkdownKB(tmp_path).search("export")[0].snippet) <= 240


def test_kb_empty_dir(tmp_path: Path) -> None:
    assert MarkdownKB(tmp_path).search("anything") == []
    assert MarkdownKB(tmp_path / "missing").search("anything") == []


def test_kb_no_overlap_returns_nothing(tmp_path: Path) -> None:
    write(tmp_path, "a.md", "# Alpha\n\nbeta gamma\n")
    assert MarkdownKB(tmp_path).search("zzz qqq") == []


def test_example_pack_has_five_articles() -> None:
    kb = MarkdownKB(EXAMPLE_KB)
    assert len(list(EXAMPLE_KB.glob("*.md"))) == 5
    assert kb.search("sso saml single sign-on")[0].path == "sso-setup.md"
    assert kb.search("webhook retry")[0].path == "webhook-retries.md"


def test_kb_skips_symlink_escaping_root(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    root.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("# Secret\n\nexport data\n", encoding="utf-8")
    (root / "link.md").symlink_to(outside)
    write(root, "ok.md", "# Ok\n\nexport data\n")
    assert [h.path for h in MarkdownKB(root).search("export")] == ["ok.md"]


def test_kb_reads_at_most_64kb_per_file(tmp_path: Path) -> None:
    write(tmp_path, "big.md", "# Big\n\n" + "filler " * 20000 + "\nneedleword\n")
    kb = MarkdownKB(tmp_path)
    assert kb.search("needleword") == []  # beyond the 64 KB cap
    assert [h.path for h in kb.search("filler")] == ["big.md"]


def test_kb_survives_bad_files(tmp_path: Path) -> None:
    (tmp_path / "bin.md").write_bytes(b"# Bin\n\n\xff\xfe export data\n")
    write(tmp_path, "ok.md", "# Ok\n\nexport data\n")
    unreadable = tmp_path / "locked.md"
    write(tmp_path, "locked.md", "# Locked\n\nexport data\n")
    unreadable.chmod(0)
    try:
        paths = [h.path for h in MarkdownKB(tmp_path).search("export", k=5)]
    finally:
        unreadable.chmod(0o644)
    assert "bin.md" in paths and "ok.md" in paths
    if os.geteuid() != 0:
        assert "locked.md" not in paths


def test_kb_nested_directories(tmp_path: Path) -> None:
    (tmp_path / "guides").mkdir()
    write(tmp_path / "guides", "x.md", "# Nested\n\nexport data\n")
    assert [h.path for h in MarkdownKB(tmp_path).search("export")] == ["guides/x.md"]


def test_symlink_loop_is_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "good.md").write_text("# Good\nreset password steps")
    (tmp_path / "a.md").symlink_to(tmp_path / "b.md")
    (tmp_path / "b.md").symlink_to(tmp_path / "a.md")
    hits = MarkdownKB(tmp_path).search("reset password")
    assert [h.path for h in hits] == ["good.md"]


def test_skipped_filenames_logged_with_repr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import firstline.tools.kb as kb_mod

    outside = tmp_path / "outside.md"
    outside.write_text("# Out\nsecret")
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "evil\nname.md").symlink_to(outside)
    messages: list[str] = []
    monkeypatch.setattr(
        kb_mod.log,
        "warning",
        lambda msg, *args: messages.append(msg % args),  # pyright: ignore[reportUnknownLambdaType]
    )
    MarkdownKB(kb).search("secret")
    assert messages and all("\n" not in m for m in messages), messages
    assert any("evil\\nname.md'" in m for m in messages), messages
