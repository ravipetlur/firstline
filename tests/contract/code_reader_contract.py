"""Contract every CodeReader must satisfy; subclass and provide a `reader` fixture.

The fixture must return a reader over the `code_repo` synthetic repo built with
`TEST_LIMITS`. Every test goes through the public `CodeReader` and `SnapshotExporter`
methods only.
"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import pytest

from contract.code_repo import (
    DESCRIPTION,
    MINIFIED,
    PLANTED_SECRETS,
    REPO,
    commit_dates,
    final_files,
)
from firstline.connectors.code.text import (
    MARK_CREDENTIAL,
    MARK_PRIVATE_KEY,
    decode,
    is_binary,
    split_lines,
)
from firstline.ports.code import (
    CodeReader,
    InvalidRequestError,
    PathNotAllowedError,
    PathNotFoundError,
    QueryTimeoutError,
    RepoInfo,
    SnapshotExporter,
    SnapshotInfo,
    UnknownRepoError,
)

INVISIBLE_TOKENS = (
    "dotenvonly",
    "pemonly",
    "secretdironly",
    "keyonly",
    "credjsononly",
    "vendoronly",
    "pngonly",
    "bigonly",
)

# Visible at the last commit: regular, <= 4096 bytes, not denied, not excluded. A binary
# file (`assets/logo.png`) is listed but refused by `read` and skipped by `search`.
VISIBLE_PATHS = sorted(
    [
        "README.md",
        "app/db.py",
        "assets/logo.png",
        "config/settings.py",
        "docs/crlf.txt",
        "ops/docker-compose.yml",
        "src/api/handlers.py",
        "src/billing/__init__.py",
        "src/billing/invoice.py",
        "src/fixtures/aaa.txt",
        "src/long.py",
        "src/messages.py",
        "src/web/app.min.js",
    ]
)

SUBJECTS = ["Add retry to export handler", "Fix currency rounding", "Initial import"]


# Left out of every snapshot, with the reason the export reports.
EXPORT_SKIPPED = {
    ".env": "denied",
    "deploy/server.pem": "denied",
    "secrets/api.txt": "denied",
    "keys/id_rsa": "denied",
    "config/credentials.json": "denied",
    "vendor/lib.js": "excluded",
    "assets/logo.png": "binary",
    "big/data.txt": "too_large",
    "src/link_to_env": "symlink",
}


class ExportingReader(CodeReader, SnapshotExporter, Protocol):
    """What the contract readers are: a `CodeReader` that also exports snapshots."""


def _line_of(path: str, needle: str) -> int:
    lines = final_files()[path].decode().split("\n")
    return next(i for i, line in enumerate(lines) if needle in line) + 1


def make_writable(top: Path) -> None:
    """Give the owner write access to every directory under `top` again.

    Snapshots are read-only (directories `0555`); pytest needs to remove them.
    """
    for dirpath, _, _ in os.walk(top):
        os.chmod(dirpath, 0o755)


def tree_on_disk(top: Path) -> dict[str, tuple[int, bytes | None]]:
    """Every entry under `top` (symlinks not followed): relative path -> (mode, file bytes)."""
    out: dict[str, tuple[int, bytes | None]] = {}
    for dirpath, dirnames, filenames in os.walk(top):
        for name in [*dirnames, *filenames]:
            path = Path(dirpath, name)
            st = path.lstat()
            data = path.read_bytes() if stat.S_ISREG(st.st_mode) else None
            out[path.relative_to(top).as_posix()] = (st.st_mode, data)
    return out


def files_on_disk(top: Path) -> list[str]:
    """Sorted relative paths of every non-directory entry under `top` (symlinks included)."""
    return sorted(p for p, (mode, _) in tree_on_disk(top).items() if not stat.S_ISDIR(mode))


class CodeReaderContract:
    __test__ = False

    @pytest.fixture
    def reader(self) -> Any:
        raise NotImplementedError("subclasses must provide a `reader` fixture")

    def test_repos_lists_catalog(self, reader: CodeReader) -> None:
        assert reader.repos() == [
            RepoInfo(name=REPO, description=DESCRIPTION, default_branch="main")
        ]

    def test_unknown_repo_everywhere(self, reader: CodeReader) -> None:
        with pytest.raises(UnknownRepoError):
            reader.search("nope", "x")
        with pytest.raises(UnknownRepoError):
            reader.search("nope", "x", regex=True)
        with pytest.raises(UnknownRepoError):
            reader.read("nope", "README.md")
        with pytest.raises(UnknownRepoError):
            reader.list_paths("nope")
        with pytest.raises(UnknownRepoError):
            reader.recent_changes("nope")

    def test_search_literal(self, reader: CodeReader) -> None:
        hits = reader.search(REPO, "currency mismatch")
        assert len(hits) == 1
        hit = hits[0]
        assert hit.path == "src/billing/invoice.py"
        assert hit.line == _line_of("src/billing/invoice.py", "currency mismatch")
        assert "currency mismatch" in hit.snippet

    def test_search_regex_and_glob(self, reader: CodeReader) -> None:
        hits = reader.search(REPO, r"export\s+failed", regex=True)
        assert hits and {h.path for h in hits} == {"src/api/handlers.py"}
        hits = reader.search(REPO, "def ", path_glob="src/api/**")
        assert hits and all(h.path.startswith("src/api/") for h in hits)
        hits = reader.search(REPO, "fixture", path_glob="*.md")
        assert hits and all(h.path.endswith(".md") for h in hits)

    def test_search_max_hits(self, reader: CodeReader) -> None:
        assert len(reader.search(REPO, "def ")) > 1
        assert len(reader.search(REPO, "def ", max_hits=1)) == 1

    def test_search_hides_invisible_files(self, reader: CodeReader) -> None:
        for token in INVISIBLE_TOKENS:
            assert reader.search(REPO, token) == [], token
            assert reader.search(REPO, token, regex=True) == [], token

    def test_search_rejects_bad_queries(self, reader: CodeReader) -> None:
        for query in ("", "a\nb", "a\rb", "a\0b", "x" * 257):
            with pytest.raises(InvalidRequestError):
                reader.search(REPO, query)
        with pytest.raises(InvalidRequestError):
            reader.search(REPO, "(", regex=True)
        with pytest.raises(InvalidRequestError):
            reader.search(REPO, "x", path_glob="../*")

    def test_regex_timeout(self, reader: CodeReader) -> None:
        started = time.monotonic()
        with pytest.raises(QueryTimeoutError):
            reader.search(REPO, "(a|a)+$", regex=True, path_glob="src/fixtures/*")
        assert time.monotonic() - started < 3

    def test_read_slice(self, reader: CodeReader) -> None:
        part = reader.read(REPO, "README.md", 1, 1)
        assert part.path == "README.md"
        assert part.text == "# Web app"
        assert (part.start_line, part.end_line) == (1, 1)
        assert part.total_lines == 2
        assert part.commit
        assert part.truncated is False
        whole = reader.read(REPO, "./README.md")
        assert whole.text == "# Web app\nSynthetic fixture repo."
        assert (whole.end_line, whole.truncated) == (2, False)

    def test_read_caps_lines(self, reader: CodeReader) -> None:
        part = reader.read(REPO, "src/long.py")
        assert part.total_lines == 80
        assert part.end_line - part.start_line + 1 == 50
        assert part.truncated is True
        assert part.text.split("\n")[-1] == "x_50 = 50"
        rest = reader.read(REPO, "src/long.py", 51)
        assert (rest.start_line, rest.end_line, rest.truncated) == (51, 80, False)

    def test_read_rejects_escape(self, reader: CodeReader) -> None:
        for path in ("../x", "/etc/passwd", "src/../.env", "", "a\\b"):
            with pytest.raises(PathNotAllowedError):
                reader.read(REPO, path)

    def test_read_refuses_symlink_denied_excluded_binary_big(self, reader: CodeReader) -> None:
        for path in (
            "src/link_to_env",
            ".env",
            ".env.production",
            "deploy/server.pem",
            "secrets/api.txt",
            "keys/id_rsa",
            "config/credentials.json",
            "vendor/lib.js",
            "assets/logo.png",
            "big/data.txt",
        ):
            with pytest.raises(PathNotAllowedError):
                reader.read(REPO, path)

    def test_read_missing(self, reader: CodeReader) -> None:
        with pytest.raises(PathNotFoundError):
            reader.read(REPO, "src/nope.py")
        with pytest.raises(PathNotFoundError, match="directory"):
            reader.read(REPO, "src/billing")

    def test_read_bad_range(self, reader: CodeReader) -> None:
        with pytest.raises(InvalidRequestError):
            reader.read(REPO, "README.md", start_line=0)
        with pytest.raises(InvalidRequestError):
            reader.read(REPO, "README.md", start_line=2, end_line=1)
        with pytest.raises(InvalidRequestError):
            reader.read(REPO, "README.md", start_line=10_000)

    def test_planted_secrets_never_returned(self, reader: CodeReader) -> None:
        part = reader.read(REPO, "config/settings.py")
        outputs = [part.text]
        assert part.total_lines == len(final_files()["config/settings.py"].decode().splitlines())
        assert MARK_CREDENTIAL in part.text  # code pre-scrub (quoted literals)
        assert MARK_PRIVATE_KEY in part.text  # code pre-scrub (PEM block)
        # The comment line repeats two pre-scrubbed values: the pre-scrub sweeps them.
        legacy = part.text.split("\n")[_line_of("config/settings.py", "# legacy keys") - 1]
        assert legacy == f"# legacy keys: {MARK_CREDENTIAL} {MARK_CREDENTIAL}"
        assert "<EMAIL_" in part.text  # the existing Redactor
        searches: list[tuple[str, bool]] = [
            ("AKIA", False),
            ("ghp_", False),
            (r"ghp_\w+", True),
            ("FAKEFAKE", False),
            ("BEGIN", False),
            ("example.com", False),
            ("legacy keys", False),
            ("GITHUB_TOKEN", False),
            ("ADMIN", False),
        ]
        snippets: list[str] = []
        for query, is_regex in searches:
            snippets += [h.snippet for h in reader.search(REPO, query, regex=is_regex)]
        assert len(snippets) >= 3  # the context searches do return lines
        outputs += snippets
        for out in outputs:
            for secret in PLANTED_SECRETS:
                assert secret not in out

    def test_prescrubbed_value_copies_never_leave(self, reader: CodeReader) -> None:
        # Each value is pre-scrubbed where it is assigned; its other copies (a connection
        # URL, a comment) match no pre-scrub pattern and no Redactor detector.
        compose = reader.read(REPO, "ops/docker-compose.yml").text
        assert f"postgres://app:{MARK_CREDENTIAL}@db:5432/app" in compose
        db = reader.read(REPO, "app/db.py").text
        assert db.split("\n")[2:] == [
            f'DB_PASSWORD = "{MARK_CREDENTIAL}"',
            f"# hint {MARK_CREDENTIAL}",
        ]
        outputs = [compose, db]
        for query, is_regex in (
            ("DATABASE_URL", False),
            ("postgres://app:", False),
            ("POSTGRES_PASSWORD", False),
            ("DB_PASSWORD", False),
            ("# hint", False),
            (r"app:\S+", True),
            (r"hint \S+", True),
        ):
            hits = reader.search(REPO, query, regex=is_regex)
            assert hits, query
            outputs += [h.snippet for h in hits]
        for out in outputs:
            assert "FAKEFAKEFAKE0000" not in out and "FAKEFAKEFAKE0001" not in out
        for value in ("FAKEFAKEFAKE0000", "FAKEFAKEFAKE0001", "FAKEFAKE"):
            assert reader.search(REPO, value) == [], value
            assert reader.search(REPO, value, regex=True) == [], value

    def test_search_is_not_a_secret_oracle(self, reader: CodeReader) -> None:
        assert reader.search(REPO, "AKIAFAKEFAKEFAKE0000") == []
        assert reader.search(REPO, "ops@example.com") == []

    def test_regex_lookaround_is_not_a_secret_oracle(self, reader: CodeReader) -> None:
        # The look-ahead selects a line only if it holds the guessed secret prefix. Matching
        # runs on the redacted text with every placeholder and marker masked, so no guess
        # can match; the second branch selects the lines that hold the secrets by their
        # visible text. A right and a wrong guess must give the same, non-empty answer.
        visible = r"^(?=[^\n]*(?:# legacy keys|GITHUB_TOKEN|ADMIN))"
        for right, wrong in (
            ("AKIAFAKEF", "AKIAFAKEX"),
            ("ghp_FAKEFA", "ghp_FAKEXX"),
            ("ops@ex", "ops@zz"),
        ):
            answers = [
                reader.search(REPO, rf"^(?=[^\n]*{guess})|{visible}", regex=True)
                for guess in (right, wrong)
            ]
            assert answers[0], right  # the visible branch alone finds the lines
            assert answers[0] == answers[1], right

    def test_queries_never_match_inside_a_replacement(self, reader: CodeReader) -> None:
        # Matching runs on the redacted text with every placeholder and pre-scrub marker
        # masked, so no query matches inside or across one, with or without a raw
        # prefilter. Snippets still show the placeholders.
        for query in (
            "# legacy keys: <SECRET_",
            "> <SECRET_",
            'ADMIN = "<EMAIL_',
            'GITHUB_TOKEN = "<REDACTED_CREDENTIAL>"',
            "<REDACTED_CREDENTIAL>",
            "REDACTED",
            "SECRET_",
            "EMAIL_",
        ):
            assert reader.search(REPO, query) == [], query
        for pattern in (r"<SECRET_[0-9a-f]{6}>", r"REDACTED_\w+", r"EMAIL_[0-9a-f]+", r"\w>"):
            assert reader.search(REPO, pattern, regex=True) == [], pattern
        path = "config/settings.py"
        [hit] = reader.search(REPO, 'ADMIN = "')
        assert (hit.path, hit.line) == (path, _line_of(path, "ADMIN"))
        assert "<EMAIL_" in hit.snippet

    def test_glued_secret_copy_is_redacted(self, reader: CodeReader) -> None:
        # src/messages.py line 3 glues the key to a literal backslash-n; only line 44 holds
        # a copy a detector can see. Redaction covers the whole file before any slicing.
        part = reader.read(REPO, "src/messages.py", 1, 20)
        assert "MSG = " in part.text and "<SECRET_" in part.text
        literal = reader.search(REPO, "MSG")
        pattern = reader.search(REPO, "MSG", regex=True)
        assert [(h.path, h.line) for h in literal] == [("src/messages.py", 3)]
        assert [(h.path, h.line) for h in pattern] == [("src/messages.py", 3)]
        for out in [part.text, literal[0].snippet, pattern[0].snippet]:
            for secret in PLANTED_SECRETS:
                assert secret not in out
        assert reader.search(REPO, "nAKIAFAKE") == []
        assert reader.search(REPO, r"nAKIA\w+", regex=True) == []

    def test_crlf_file(self, reader: CodeReader) -> None:
        assert reader.read(REPO, "docs/crlf.txt").text == "one\ntwo needle"
        hits = reader.search(REPO, "needle", path_glob="docs/*")
        assert [(h.path, h.line) for h in hits] == [("docs/crlf.txt", 2)]
        assert "\r" not in hits[0].snippet

    def test_long_line_marker_and_snippet_cap(self, reader: CodeReader) -> None:
        hits = reader.search(REPO, "needle", path_glob="src/web/*")
        assert len(hits) == 1
        assert len(hits[0].snippet) <= 240 and "needle" in hits[0].snippet
        part = reader.read(REPO, "src/web/app.min.js")
        assert part.text.startswith("[line 1 omitted:")
        assert "needle" not in part.text

    def test_list_paths(self, reader: CodeReader) -> None:
        paths = reader.list_paths(REPO)
        assert paths == sorted(paths)
        assert paths == VISIBLE_PATHS
        for hidden in (
            ".env",
            "deploy/server.pem",
            "secrets/api.txt",
            "keys/id_rsa",
            "config/credentials.json",
            "vendor/lib.js",
            "big/data.txt",
            "src/link_to_env",
        ):
            assert hidden not in paths
        assert reader.list_paths(REPO, "src/**/*.py") == [
            "src/api/handlers.py",
            "src/billing/__init__.py",
            "src/billing/invoice.py",
            "src/long.py",
            "src/messages.py",
        ]
        assert len(reader.list_paths(REPO, max_paths=2)) == 2
        assert len(reader.list_paths(REPO, max_paths=0)) == 1  # clamped to 1..max
        assert len(reader.list_paths(REPO, max_paths=-5)) == 1
        with pytest.raises(InvalidRequestError):
            reader.list_paths(REPO, "../*")

    def test_recent_changes(self, reader: CodeReader) -> None:
        commits = reader.recent_changes(REPO)
        assert len(commits) == 3
        assert commits[0].subject == SUBJECTS[0]
        assert commits[1].subject.startswith(SUBJECTS[1])
        assert "ops@example.com" not in commits[1].subject
        assert "<EMAIL_" in commits[1].subject
        assert commits[2].subject == SUBJECTS[2]
        assert [c.date for c in commits] == commit_dates()
        assert all(c.date.tzinfo is not None for c in commits)
        assert len({c.sha for c in commits}) == 3 and all(c.sha for c in commits)
        assert commits[0].files == ("src/api/handlers.py",)
        assert commits[0].files_total == 1
        first = commits[2]
        assert "README.md" in first.files
        for hidden in (".env", "deploy/server.pem", "secrets/api.txt", "vendor/lib.js"):
            assert hidden not in first.files
        assert first.files_total == len(first.files)
        assert all("src/link_to_env" not in c.files for c in commits)  # symlink

    def test_recent_changes_filters(self, reader: CodeReader) -> None:
        by_dir = reader.recent_changes(REPO, "src/api")
        assert [c.subject for c in by_dir] == [SUBJECTS[0], SUBJECTS[2]]
        assert all(f.startswith("src/api/") for c in by_dir for f in c.files)
        assert reader.recent_changes(REPO, "deploy") == []  # only denied files there
        assert reader.recent_changes(REPO, "src/link_to_env") == []  # a symlink
        since = datetime(2026, 11, 5, tzinfo=UTC)
        subjects = [c.subject for c in reader.recent_changes(REPO, since=since)]
        assert len(subjects) == 2
        assert subjects[0] == SUBJECTS[0] and subjects[1].startswith(SUBJECTS[1])
        assert [c.subject for c in reader.recent_changes(REPO, max_commits=1)] == [SUBJECTS[0]]
        newest = reader.recent_changes(REPO, since=commit_dates()[0])  # `since` is inclusive
        assert [c.subject for c in newest] == [SUBJECTS[0]]

    def test_recent_changes_rejects(self, reader: CodeReader) -> None:
        with pytest.raises(InvalidRequestError):
            reader.recent_changes(REPO, since=datetime(2026, 11, 5))
        with pytest.raises(PathNotAllowedError):
            reader.recent_changes(REPO, "../x")
        with pytest.raises(PathNotAllowedError):
            reader.recent_changes(REPO, "secrets")
        with pytest.raises(PathNotAllowedError):
            reader.recent_changes(REPO, "vendor")  # excluded by the catalog
        with pytest.raises(PathNotAllowedError):
            reader.recent_changes(REPO, "vendor/lib.js")

    # -- snapshot export ----------------------------------------------------------------

    @pytest.fixture
    def export_root(self, tmp_path: Path) -> Iterator[Path]:
        """A fresh, not yet existing export root; made writable again on teardown."""
        yield tmp_path / "run"
        make_writable(tmp_path)

    def test_export_layout_and_files(self, reader: ExportingReader, export_root: Path) -> None:
        info = reader.export_snapshot(REPO, export_root)
        assert isinstance(info, SnapshotInfo)
        assert info.repo == REPO
        assert info.repo_dir == export_root.resolve() / REPO
        assert info.repo_dir.is_absolute()
        listed = reader.list_paths(REPO, max_paths=1000)
        text_paths = [p for p in listed if not is_binary(final_files()[p])]
        assert info.files == tuple(sorted(text_paths))
        assert set(listed) - set(info.files) == {"assets/logo.png"}
        for path in info.files:
            assert (info.repo_dir / path).is_file(), path
        assert info.file_count == len(info.files)
        assert info.total_bytes == sum((info.repo_dir / p).stat().st_size for p in info.files)
        assert info.commit == reader.read(REPO, "README.md").commit
        assert (info.truncated, info.truncated_reason) == (False, None)
        assert files_on_disk(info.repo_dir) == list(info.files)  # nothing else, no symlinks
        assert list(export_root.iterdir()) == [info.repo_dir]

    def test_export_redacts_planted_secrets(
        self, reader: ExportingReader, export_root: Path
    ) -> None:
        info = reader.export_snapshot(REPO, export_root)
        for path in files_on_disk(info.repo_dir):
            data = (info.repo_dir / path).read_bytes()
            for value in (*PLANTED_SECRETS, *INVISIBLE_TOKENS):
                assert value.encode() not in data, (path, value)
        settings = (info.repo_dir / "config/settings.py").read_text()
        assert MARK_CREDENTIAL in settings and MARK_PRIVATE_KEY in settings
        assert "<EMAIL_" in settings
        legacy = settings.split("\n")[_line_of("config/settings.py", "# legacy keys") - 1]
        assert legacy == f"# legacy keys: {MARK_CREDENTIAL} {MARK_CREDENTIAL}"
        compose = (info.repo_dir / "ops/docker-compose.yml").read_text()
        assert f"postgres://app:{MARK_CREDENTIAL}@db:5432/app" in compose
        assert "<SECRET_" in (info.repo_dir / "src/messages.py").read_text()  # glued copy

    def test_export_is_line_preserving(self, reader: ExportingReader, export_root: Path) -> None:
        info = reader.export_snapshot(REPO, export_root)
        sources = final_files()
        for path in info.files:
            source = decode(sources[path])
            exported = (info.repo_dir / path).read_bytes().decode()
            assert len(split_lines(exported)) == len(split_lines(source)), path
            raw_lines = sources[path].decode().split("\n")
            out_lines = exported.split("\n")
            assert len(out_lines) == len(raw_lines), path
            assert exported.endswith("\n") == source.endswith("\n"), path
            for number, (raw, out) in enumerate(zip(raw_lines, out_lines, strict=True), 1):
                line = raw.removesuffix("\r")
                if "PRIVATE KEY" in line:  # PEM armour: the pre-scrub marks the whole block
                    assert out == MARK_PRIVATE_KEY, (path, number)
                elif "@" not in line and not any(s in line for s in PLANTED_SECRETS):
                    assert out == line, (path, number)
        assert (info.repo_dir / "docs/crlf.txt").read_bytes() == b"one\ntwo needle\n"
        minified = (info.repo_dir / "src/web/app.min.js").read_bytes()
        assert minified == MINIFIED  # one 4090-character line, no marker

    def test_export_leaves_out_secrets_symlinks_and_binaries(
        self, reader: ExportingReader, export_root: Path
    ) -> None:
        info = reader.export_snapshot(REPO, export_root)
        for path in EXPORT_SKIPPED:
            assert not os.path.lexists(info.repo_dir / path), path
        for directory in ("deploy", "secrets", "keys", "vendor", "assets", "big"):
            assert not os.path.lexists(info.repo_dir / directory), directory
        assert {s.path: s.reason for s in info.skipped} == EXPORT_SKIPPED
        assert [s.path for s in info.skipped] == sorted(EXPORT_SKIPPED)
        assert info.skipped_total == len(EXPORT_SKIPPED)

    def test_export_permissions(self, reader: ExportingReader, export_root: Path) -> None:
        info = reader.export_snapshot(REPO, export_root)
        tree = tree_on_disk(info.repo_dir)
        assert stat.S_IMODE(info.repo_dir.lstat().st_mode) == 0o555
        dirs = [p for p, (mode, _) in tree.items() if stat.S_ISDIR(mode)]
        assert {"src", "src/billing", "config"} <= set(dirs)
        for path, (mode, _) in tree.items():
            assert stat.S_ISDIR(mode) or stat.S_ISREG(mode), path
            assert stat.S_IMODE(mode) == (0o555 if stat.S_ISDIR(mode) else 0o444), path

    def test_export_size_cap_truncates(self, reader: ExportingReader, export_root: Path) -> None:
        info = reader.export_snapshot(REPO, export_root, max_total_bytes=200)
        assert info.truncated is True
        assert info.truncated_reason == "size"
        assert 0 < info.total_bytes <= 200
        assert info.total_bytes == sum((info.repo_dir / p).stat().st_size for p in info.files)
        assert files_on_disk(info.repo_dir) == list(info.files)
        capped = [s.path for s in info.skipped if s.reason == "over_total_cap"]
        assert capped
        assert max(info.files) < min(capped)  # written in sorted order, then stopped
        # Every visible file was written, found binary before the stop, or capped.
        binary = [s.path for s in info.skipped if s.reason == "binary"]
        assert sorted([*info.files, *capped, *binary]) == VISIBLE_PATHS
        assert info.skipped_total >= len(info.skipped)
        hidden = {p for p, reason in EXPORT_SKIPPED.items() if reason != "binary"}
        assert info.skipped_total == len(hidden) + len(binary) + len(capped)

    def test_export_refuses_existing_repo_dir_and_bad_ref(
        self, reader: ExportingReader, export_root: Path
    ) -> None:
        info = reader.export_snapshot(REPO, export_root)
        before = tree_on_disk(info.repo_dir)
        with pytest.raises(InvalidRequestError):
            reader.export_snapshot(REPO, export_root)
        assert tree_on_disk(info.repo_dir) == before
        assert stat.S_IMODE(info.repo_dir.lstat().st_mode) == 0o555
        for bad in ("0" * 40, "HEAD", "main", info.commit[:12], info.commit.upper(), ""):
            with pytest.raises(InvalidRequestError):
                reader.export_snapshot(REPO, export_root / "bad", ref=bad)
        assert not (export_root / "bad").exists()  # refused before anything was created
        pinned = reader.export_snapshot(REPO, export_root / "pinned", ref=info.commit)
        assert (pinned.commit, pinned.files) == (info.commit, info.files)
        assert pinned.repo_dir == (export_root / "pinned").resolve() / REPO
        with pytest.raises(UnknownRepoError):
            reader.export_snapshot("nope", export_root / "unknown")
        assert not (export_root / "unknown").exists()
