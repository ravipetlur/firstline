import itertools
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest
from contract.code_reader_contract import CodeReaderContract
from contract.code_repo import REPO, TEST_LIMITS, fake_repo, spec

from firstline.connectors.code import guarded
from firstline.connectors.code.catalog import RepoCatalog, RepoSpec
from firstline.connectors.code.fake import FakeCodeReader, FakeRepo, InMemoryBackend
from firstline.connectors.code.guarded import (
    DEFAULT_LIMITS,
    CodeLimits,
    GuardedCodeReader,
    RawCommit,
)
from firstline.connectors.code.text import MARK_CREDENTIAL, MARK_PRIVATE_KEY
from firstline.ports.code import (
    CodeReader,
    InvalidRequestError,
    PathNotAllowedError,
    PathNotFoundError,
    QueryTimeoutError,
    RepoUnavailableError,
)
from firstline.safety import redact
from firstline.safety.redact import RedactionError, Redactor

URL = "file:///fake/web-app.git"


class TestFakeContract(CodeReaderContract):
    __test__ = True

    @pytest.fixture
    def reader(self) -> FakeCodeReader:
        return FakeCodeReader([fake_repo()], limits=TEST_LIMITS)


class _GrepBackend(InMemoryBackend):
    """Prefilters literal searches on raw bytes, as the git backend does: files holding the
    literal plus every file with a byte >= 0x80."""

    def __init__(self, repos: Sequence[FakeRepo]) -> None:
        super().__init__(repos)
        self._by_name = {r.spec.name: r for r in repos}

    def files_containing(
        self, spec: RepoSpec, commit: str, literal: str, deadline: float
    ) -> set[str] | None:
        needle = literal.encode()
        out: set[str] = set()
        for path, content in self._by_name[spec.name].files.items():
            data = content.encode() if isinstance(content, str) else content
            if needle in data or any(byte >= 0x80 for byte in data):
                out.add(path)
        return out


def _grep_reader(repo: FakeRepo, limits: CodeLimits = DEFAULT_LIMITS) -> GuardedCodeReader:
    catalog = RepoCatalog(repos=(repo.spec,))
    return GuardedCodeReader(catalog, _GrepBackend([repo]), redaction_secret=b"k", limits=limits)


class TestGrepPrefilterContract(CodeReaderContract):
    """The contract again, with a raw-bytes literal prefilter like the git backend's."""

    __test__ = True

    @pytest.fixture
    def reader(self) -> GuardedCodeReader:
        return _grep_reader(fake_repo(), TEST_LIMITS)


def _when(day: int) -> datetime:
    return datetime(2026, 11, day, 12, 0, tzinfo=UTC)


def test_fake_satisfies_protocol() -> None:
    reader: CodeReader = FakeCodeReader([fake_repo()])
    assert [r.name for r in reader.repos()] == [REPO]


def test_unsynced_fake_is_unavailable() -> None:
    repo = FakeRepo(spec=spec(URL), files={"a.py": "x\n"}, synced=False)
    reader = FakeCodeReader([repo])
    with pytest.raises(RepoUnavailableError):
        reader.read(REPO, "a.py")
    with pytest.raises(RepoUnavailableError):
        reader.search(REPO, "x")
    with pytest.raises(RepoUnavailableError):
        reader.list_paths(REPO)
    with pytest.raises(RepoUnavailableError):
        reader.recent_changes(REPO)


def test_fake_sees_later_file_changes() -> None:
    repo = fake_repo()
    reader = FakeCodeReader([repo])
    repo.files["src/new.py"] = "def added():\n    pass\n"
    assert reader.read(REPO, "src/new.py").text == "def added():\n    pass"
    assert "src/new.py" in reader.list_paths(REPO)


def test_backend_blobs_honour_deadline() -> None:
    repo = fake_repo()
    backend = InMemoryBackend([repo])
    snap = backend.snapshot(repo.spec)
    entries = [snap.entries["README.md"]]
    assert [e.path for e, _ in backend.blobs(repo.spec, entries, time.monotonic() + 5)] == [
        "README.md"
    ]
    with pytest.raises(QueryTimeoutError):
        list(backend.blobs(repo.spec, entries, time.monotonic() - 1))
    assert backend.files_containing(repo.spec, snap.commit, "x", time.monotonic() + 5) is None


def test_backend_log_filters_by_path_since_and_limit() -> None:
    repo = fake_repo()
    backend = InMemoryBackend([repo])
    commit = repo.commit
    by_dir = backend.log(repo.spec, commit, "src/api", None, 10)
    assert [c.subject for c in by_dir] == ["Add retry to export handler", "Initial import"]
    assert backend.log(repo.spec, commit, "src/ap", None, 10) == []
    by_file = backend.log(repo.spec, commit, "src/billing/invoice.py", None, 10)
    assert len(by_file) == 2
    since = repo.commits[1].date
    assert len(backend.log(repo.spec, commit, None, since, 10)) == 2  # inclusive
    assert len(backend.log(repo.spec, commit, None, None, 1)) == 1


def test_search_skips_file_whose_prescrub_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)
    real = guarded.prescrub

    def failing(text: str, path: str, *, timeout_s: float | None = None) -> str:
        if path == "src/billing/invoice.py":
            raise RedactionError("boom")
        return real(text, path, timeout_s=timeout_s)

    monkeypatch.setattr(guarded, "prescrub", failing)
    with caplog.at_level(logging.WARNING, logger=guarded.__name__):
        assert reader.search(REPO, "currency mismatch") == []
    assert "src/billing/invoice.py" in caplog.text
    assert "currency" not in caplog.text  # path only, never content
    assert reader.search(REPO, "export failed")
    with pytest.raises(PathNotAllowedError, match="redacted"):
        reader.read(REPO, "src/billing/invoice.py")


def test_prescrub_is_bounded_by_the_search_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = FakeCodeReader([fake_repo()], limits=CodeLimits(search_timeout_s=0.5))
    real = guarded.prescrub
    seen: list[float | None] = []

    def recording(text: str, path: str, *, timeout_s: float | None = None) -> str:
        seen.append(timeout_s)
        return real(text, path, timeout_s=timeout_s)

    monkeypatch.setattr(guarded, "prescrub", recording)
    reader.search(REPO, "currency mismatch")
    assert seen and all(t is not None and 0 < t <= 0.5 for t in seen)

    def slow_failure(text: str, path: str, *, timeout_s: float | None = None) -> str:
        time.sleep((timeout_s or 0) + 0.01)
        raise RedactionError("timed out")

    monkeypatch.setattr(guarded, "prescrub", slow_failure)
    with pytest.raises(QueryTimeoutError):
        reader.search(REPO, "currency mismatch")


def test_redactor_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)

    def failing(self: Redactor, text: str) -> str:
        raise RedactionError("boom")

    monkeypatch.setattr(Redactor, "redact", failing)
    assert reader.search(REPO, "currency mismatch") == []
    assert reader.search(REPO, "currency", regex=True) == []
    with pytest.raises(PathNotAllowedError, match="redacted"):
        reader.read(REPO, "README.md")
    assert {c.subject for c in reader.recent_changes(REPO)} == {"[subject withheld]"}


def test_commit_subjects_are_prescrubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    commits = [
        RawCommit(
            sha="1" * 40,
            date=_when(1),
            subject='set password="FAKEFAKEFAKE0000" for staging (was FAKEFAKEFAKE0000)',
            files=("a.py",),
        )
    ]
    repo = FakeRepo(spec=spec(URL), files={"a.py": "x = 1\n"}, commits=commits)
    [change] = FakeCodeReader([repo]).recent_changes(REPO)
    assert change.subject == (
        f'set password="{MARK_CREDENTIAL}" for staging (was {MARK_CREDENTIAL})'
    )

    def failing(text: str, path: str, *, timeout_s: float | None = None) -> str:
        raise RedactionError("boom")

    monkeypatch.setattr(guarded, "prescrub", failing)
    [change] = FakeCodeReader([repo]).recent_changes(REPO)
    assert change.subject == "[subject withheld]"


def test_caps_are_clamped() -> None:
    files = {f"src/m{i}.py": "def f():\n    pass\n" for i in range(5)}
    commits = [
        RawCommit(
            sha="1" * 40,
            date=_when(1),
            subject="Bulk \x1b[31mchange\n" + "y" * 400,
            files=tuple(sorted(files)) + ("secrets/x.txt",),
        ),
        RawCommit(sha="2" * 40, date=_when(2), subject="second", files=()),
    ]
    commits.reverse()
    repo = FakeRepo(spec=spec(URL), files=dict(files), commits=commits)
    limits = CodeLimits(max_hits=2, max_paths=3, max_commits=1, max_files_per_commit=2)
    reader = FakeCodeReader([repo], limits=limits)
    assert len(reader.search(REPO, "def ", max_hits=1000)) == 2
    assert len(reader.search(REPO, "def ", max_hits=0)) == 1
    assert len(reader.search(REPO, "def ", max_hits=-5)) == 1
    assert len(reader.list_paths(REPO, max_paths=1000)) == 3
    assert len(reader.list_paths(REPO, max_paths=-5)) == 1
    assert len(reader.recent_changes(REPO, max_commits=1000)) == 1
    assert len(reader.recent_changes(REPO, max_commits=-5)) == 1
    [older] = FakeCodeReader([repo], limits=CodeLimits(max_files_per_commit=2)).recent_changes(
        REPO, since=_when(1), max_commits=5
    )[1:]
    assert older.files == ("src/m0.py", "src/m1.py")
    assert older.files_total == 5
    assert older.subject.startswith("Bulk  [31mchange y")
    assert len(older.subject) == 200


def test_read_byte_cap_never_overshoots() -> None:
    lines = [f"line {i:03d} " + "z" * 90 for i in range(1, 21)]  # 99 bytes each
    repo = FakeRepo(spec=spec(URL), files={"a.txt": "\n".join(lines)})
    part = FakeCodeReader([repo], limits=CodeLimits(max_read_bytes=500)).read(REPO, "a.txt")
    assert (part.end_line, part.truncated) == (5, True)  # 5 * 99 + 4 newlines = 499 bytes
    assert part.text.split("\n") == lines[:5]
    assert len(part.text.encode()) <= 500
    narrow = FakeCodeReader([repo], limits=CodeLimits(max_read_bytes=50))
    head = narrow.read(REPO, "a.txt", 2, 2)  # a first line alone over the cap is cut
    assert (head.start_line, head.end_line, head.truncated) == (2, 2, True)
    assert head.text == lines[1][:50]


def test_read_edge_cases() -> None:
    files = {"empty.txt": b"", "src/only.py": b"x = 1\n", "deploy/k.pem": b"k"}
    repo = FakeRepo(spec=spec(URL), files=dict(files))
    reader = FakeCodeReader([repo])
    empty = reader.read(REPO, "empty.txt")
    assert (empty.text, empty.total_lines, empty.truncated) == ("", 0, False)
    assert (empty.start_line, empty.end_line) == (1, 0)
    with pytest.raises(InvalidRequestError):
        reader.read(REPO, "empty.txt", start_line=2)
    with pytest.raises(PathNotFoundError, match="directory"):
        reader.read(REPO, "src")
    # A directory holding only invisible files is reported like any missing path.
    with pytest.raises(PathNotFoundError) as excinfo:
        reader.read(REPO, "deploy")
    assert "directory" not in str(excinfo.value)
    with pytest.raises(InvalidRequestError):
        reader.read(REPO, "src/only.py", start_line=2)


def test_regex_search_redacts_large_files_in_chunks() -> None:
    # ~180k characters: more than one Redactor chunk; the secret sits past the first one.
    lines = [f"row {i:05d} " + "q" * 50 for i in range(1, 3001)]
    lines[2499] = 'owner = "ops@example.com"  # AKIAFAKEFAKEFAKE0000'
    repo = FakeRepo(spec=spec(URL), files={"big.txt": "\n".join(lines)})
    reader = FakeCodeReader([repo])
    [hit] = reader.search(REPO, r"^owner\b[^\n]*#", regex=True)
    assert hit.line == 2500
    assert "ops@example.com" not in hit.snippet and "AKIAFAKE" not in hit.snippet
    assert "<EMAIL_" in hit.snippet
    assert [h.line for h in reader.search(REPO, r"row 02999\b", regex=True)] == [2999]
    assert reader.search(REPO, r"AKIA\w+", regex=True) == []


@pytest.mark.parametrize("prefilter", [False, True])
def test_glued_copy_in_another_redaction_chunk(prefilter: bool) -> None:
    # Line 3 glues the key to a literal backslash-n; the only detectable copy is on line
    # 2600, in a later Redactor chunk (~143k characters in all).
    lines = [f'NOTE_{i:04d} = "' + "n" * 40 + '"' for i in range(1, 2601)]
    lines[2] = 'MSG = "x\\nAKIAFAKEFAKEFAKE0000"'
    lines[2599] = "# AKIAFAKEFAKEFAKE0000"
    text = "\n".join(lines) + "\n"
    assert len(text) > 2 * 60_000
    repo = FakeRepo(spec=spec(URL), files={"src/big_messages.py": text})
    reader = _grep_reader(repo) if prefilter else FakeCodeReader([repo])
    outputs = [reader.read(REPO, "src/big_messages.py", 1, 20).text]
    outputs += [h.snippet for h in reader.search(REPO, "MSG")]
    outputs += [h.snippet for h in reader.search(REPO, "MSG", regex=True)]
    assert len(outputs) == 3
    assert all("AKIAFAKEFAKEFAKE0000" not in out for out in outputs)
    assert "<SECRET_" in outputs[1]
    assert reader.search(REPO, "nAKIAFAKE") == []
    assert reader.search(REPO, r"nAKIA\w+", regex=True) == []


@pytest.mark.parametrize("prefilter", [False, True])
@pytest.mark.parametrize("token", ["ghp_0123456789abcdef0123", "ghp_ZYXWVUTSRQPONMLKJIHG"])
def test_placeholder_fragments_reveal_nothing(token: str, prefilter: bool) -> None:
    # The model sees `# <SECRET_hhhhhh>`, but matching runs with the placeholder masked:
    # no fragment of it ever hits, whether the hidden token is full of such fragments
    # (the first token) or holds none of them (the second).
    repo = FakeRepo(spec=spec(URL), files={"t.txt": f"# {token}\n"})
    reader = _grep_reader(repo) if prefilter else FakeCodeReader([repo])
    line = reader.read(REPO, "t.txt").text
    assert token not in line and "<SECRET_" in line
    for pair in itertools.product("0123456789abcdef", repeat=2):
        fragment = "".join(pair)
        assert reader.search(REPO, fragment) == [], fragment
    assert [h.line for h in reader.search(REPO, "# ")] == [1]


class _RecordingGrepBackend(_GrepBackend):
    def __init__(self, repos: Sequence[FakeRepo]) -> None:
        super().__init__(repos)
        self.asked: list[str] = []

    def files_containing(
        self, spec: RepoSpec, commit: str, literal: str, deadline: float
    ) -> set[str] | None:
        self.asked.append(literal)
        return super().files_containing(spec, commit, literal, deadline)


def test_every_literal_uses_the_raw_prefilter() -> None:
    files: dict[str, bytes | str] = {
        "a.py": "x -> y  # 404\n",
        "b.html": "<div>ab</div>\n",
        "c.py": 'owner = "ops@example.com"\n',
    }
    repo = FakeRepo(spec=spec(URL), files=files)
    backend = _RecordingGrepBackend([repo])
    reader = GuardedCodeReader(
        RepoCatalog(repos=(repo.spec,)), backend, redaction_secret=b"k", limits=TEST_LIMITS
    )
    queries = ["->", "404", "<div>", "ab", "<EMAIL_", "REDACTED", "9"]
    found = {q: [h.path for h in reader.search(REPO, q)] for q in queries}
    assert backend.asked == queries
    assert found == {
        "->": ["a.py"],
        "404": ["a.py"],
        "<div>": ["b.html"],
        "ab": ["b.html"],
        "<EMAIL_": [],
        "REDACTED": [],
        "9": [],
    }
    reader.search(REPO, "ab", regex=True)  # regex mode: no prefilter
    assert backend.asked == queries


def test_mask_covers_every_placeholder_kind_and_marker() -> None:
    kinds = set(guarded._PLACEHOLDER_KINDS)  # pyright: ignore[reportPrivateUsage]
    assert kinds == set(redact._PRIORITY)  # pyright: ignore[reportPrivateUsage]
    mask = guarded._mask  # pyright: ignore[reportPrivateUsage]
    parts = [f"<{kind}_0a1b2c>" for kind in sorted(kinds)] + [MARK_CREDENTIAL, MARK_PRIVATE_KEY]
    line = "a " + " b ".join(parts) + " <SECRET_xyz> <IP_0a1b2>"
    masked = mask(line)
    assert len(masked) == len(line)
    assert masked == "a " + " b ".join("\0" * len(p) for p in parts) + " <SECRET_xyz> <IP_0a1b2>"


def test_non_ascii_files_without_the_literal_are_never_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files: dict[str, bytes | str] = {
        f"docs/n{i:02d}.md": f"# Caf\u00e9 notes {i}\nsee section {i}\n" for i in range(40)
    }
    files["docs/hit.md"] = "# Caf\u00e9\nthe quota exhausted here\n"
    files["src/a.py"] = 'raise RuntimeError("quota exhausted")\n'
    repo = FakeRepo(spec=spec(URL), files=files)
    seen: list[str] = []
    real = Redactor.redact

    def recording(self: Redactor, text: str) -> str:
        seen.append(text)
        return real(self, text)

    monkeypatch.setattr(Redactor, "redact", recording)
    for reader in (FakeCodeReader([repo]), _grep_reader(repo)):
        seen.clear()
        hits = reader.search(REPO, "quota exhausted")
        assert [(h.path, h.line) for h in hits] == [("docs/hit.md", 2), ("src/a.py", 1)]
        assert len(seen) == 2 and not any("notes" in text for text in seen)
    seen.clear()
    FakeCodeReader([repo]).search(REPO, "quota exhausted", regex=True)  # no pre-check
    assert len(seen) == 42


@pytest.mark.parametrize("hidden", ["\u0338FAKEFAKEFAKE0000", "FAKEFAKEFAKE0000"])
def test_precheck_sees_normalised_and_prescrubbed_text(hidden: str) -> None:
    # NFKC and dropped format characters make these literals appear only after
    # normalisation. In c.ini, NFKC of the raw text would compose `=` with a leading
    # U+0338 of the hidden value into U+2260; the pre-check reads the pre-scrubbed text, so
    # the answer for `password=` cannot depend on the hidden value.
    files: dict[str, bytes | str] = {
        "a.md": "# XY\u00adZW and the \ufb01le\n",
        "c.ini": f"password={hidden}\n",
    }
    reader = FakeCodeReader([FakeRepo(spec=spec(URL), files=files)])
    assert [h.path for h in reader.search(REPO, "XYZW")] == ["a.md"]
    assert [h.path for h in reader.search(REPO, "the file")] == ["a.md"]
    [hit] = reader.search(REPO, "password=")
    assert (hit.path, hit.snippet) == ("c.ini", "password=" + MARK_CREDENTIAL)
    assert reader.search(REPO, "\u2260") == []


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("a{1000000}", "counted repeats"),
        ("(?:x{9999}){9999}", "counted repeats"),
        ("a{101}", "counted repeats"),
        ("a{0,101}", "counted repeats"),
        ("a{101,}", "counted repeats"),
        ("a{1,}b{2}c{3}", "counted repeats"),  # three counted repeats
        ("\\\\{101}", "counted repeats"),  # an escaped backslash, then a real repeat
        ("\\\\{1000}", "counted repeats"),
        ("\\\\{3}a{1}b{2}", "counted repeats"),
        ("a{1 01}", "counted repeats"),  # whitespace inside the braces is ignored
        ("[a]{1000}", "counted repeats"),
        ("[]a]{1000000}", "counted repeats"),
        ("[^]a]{1000000}", "counted repeats"),
        ("\\p{L}{1000}", "counted repeats"),
        # Classes are not tracked: braces count wherever they are (refusing is fine).
        ("[{1000}]", "counted repeats"),
        ("[{]", "unbalanced brace"),
        ("[{]{2}", "brace"),
        ("a{", "unbalanced brace"),
        ("\\p{L", "unbalanced brace"),
        ("{a{1000}}", "brace"),
        ("x{foo}", "brace"),
        ("(?#[)a{1000000}", "comments"),
        ("(?#a{99999})b", "comments"),
        ("(?x)a{ 1 0 0 0 0 0 0 }", "flags"),
        ("(?ix)ab", "flags"),
        ("(?x:a b)", "flags"),
        ("(?-i+x)ab", "flags"),
        ("(?V1)[[a]--[b]]{1000}", "flags"),
        ("(?V0)ab", "flags"),
    ],
)
def test_regex_limiter_refuses_fast(query: str, reason: str) -> None:
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)
    started = time.monotonic()
    with pytest.raises(InvalidRequestError, match=reason):
        reader.search(REPO, query, regex=True)
    assert time.monotonic() - started < 1


@pytest.mark.parametrize(
    "query",
    [
        "\\p{1000000,}",  # `regex` parses these as a letter plus a counted repeat
        "(?:\\N{30000,}){100}",
        "\\P{101}",
        "\\p{1,2}\\p{1,2}\\p{1,2}",  # three counted repeats
        "(?:(?:" + "()" * 122 + "){100}){100}",  # product of bounds
        "a{100}b{100}",
        "\\p{a{1000000}",  # a brace inside a property or name escape
        "\\N{a{1000000}}",
        "\\p{L{1000000}}",
        "\\p{L{1000000}",
        "(?:\\p{a{9999}}){100}",
        "\\p{a{1000000}}\\p{a{1000000}}",
    ],
)
def test_regex_limiter_counts_escape_braces_and_bounds_the_product(query: str) -> None:
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)
    started = time.monotonic()
    with pytest.raises(InvalidRequestError):
        reader.search(REPO, query, regex=True)
    assert time.monotonic() - started < 1


@pytest.mark.parametrize(
    "query",
    [
        "\\p{L}+",
        "\\p{Script=Latin}+",
        "\\p{L}\\p{^L}",
        "\\N{LATIN SMALL LETTER A}",
        "a{10}b{100}",
        "x{2,5}",
    ],
)
def test_regex_limiter_still_accepts_simple_queries(query: str) -> None:
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)
    reader.search(REPO, query, regex=True)


def test_regex_search_does_not_cache_compiled_patterns(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, object]] = []
    real = guarded.rx.compile

    def spy(pattern: str, flags: int = 0, **kwargs: object) -> object:
        seen.append(kwargs)
        return real(pattern, flags, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(guarded.rx, "compile", spy)
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)
    reader.search(REPO, "cur+ency", regex=True)
    assert seen and all(kw.get("cache_pattern") is False for kw in seen)


@pytest.mark.parametrize(
    "query", ["(?:ab){e<=1}", "x{e}", "(?:ab){1<=e<=2}", "(?:ab){i<=1,d<=1}", "x{e<=1:[a-z]}"]
)
def test_fuzzy_matching_is_rejected(query: str) -> None:
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)
    with pytest.raises(InvalidRequestError, match="fuzzy"):
        reader.search(REPO, query, regex=True)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("\\{3}", []),  # an escaped brace is a literal: `{3}` as text
        ("\\{1000}", []),
        ("\\\\{3}", []),
        ("\\p{L}+ mismatch", [("src/billing/invoice.py", 12)]),
        ("\\p{L}{2,5} mismatch", [("src/billing/invoice.py", 12)]),
        ("ex{1}port{1,2}", [("src/api/handlers.py", 6), ("src/api/handlers.py", 11)]),
        ("(?:ab){100}", []),
        ("x{}", []),  # counts as a repeat, compiles as a literal
        ("\\N{LATIN SMALL LETTER X}{2}", []),
        ("\\01", []),
        ("(?i)CURRENCY mismatch", [("src/billing/invoice.py", 12)]),
        ("(?P<w>currency) mismatch", [("src/billing/invoice.py", 12)]),
    ],
)
def test_simple_counted_repeats_are_allowed(query: str, expected: list[tuple[str, int]]) -> None:
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)
    started = time.monotonic()
    hits = reader.search(REPO, query, regex=True)
    assert [(h.path, h.line) for h in hits] == expected
    assert time.monotonic() - started < 1


@pytest.mark.parametrize(
    "query",
    [
        "\\x00",
        "\\0",
        "\\00",
        "\\000",
        "\\u0000",
        "\\U00000000",
        "\\N{NULL}",
        "\\N{nul}",
        "[\\x00-\\x1f]",
    ],
)
def test_regex_that_names_nul_is_rejected(query: str) -> None:
    # Placeholders and markers are masked with NUL; a query must never name it.
    reader = FakeCodeReader([fake_repo()], limits=TEST_LIMITS)
    with pytest.raises(InvalidRequestError, match="NUL"):
        reader.search(REPO, query, regex=True)


def test_unreadable_tree_paths_are_never_shown() -> None:
    files: dict[str, bytes | str] = {
        "bad\\name.py": "x = 1\n",
        "tab\there.py": "x = 2\n",
        "dir//odd.py": "x = 3\n",
        "ok.py": "x = 4\n",
    }
    commit = RawCommit(sha="1" * 40, date=_when(1), subject="s", files=tuple(sorted(files)))
    reader = FakeCodeReader([FakeRepo(spec=spec(URL), files=files, commits=[commit])])
    assert reader.list_paths(REPO) == ["ok.py"]
    assert [h.path for h in reader.search(REPO, "x = ")] == ["ok.py"]
    assert [h.path for h in reader.search(REPO, r"x = \d", regex=True)] == ["ok.py"]
    [change] = reader.recent_changes(REPO)
    assert (change.files, change.files_total) == (("ok.py",), 1)
    for path in ("bad\\name.py", "tab\there.py"):
        with pytest.raises(PathNotAllowedError):
            reader.read(REPO, path)


def test_recent_changes_path_rules() -> None:
    repo_spec = RepoSpec(name=REPO, url=URL, include=("*.py",))
    commit = RawCommit(
        sha="1" * 40,
        date=_when(1),
        subject="s",
        files=("src/a.py", "src/notes.txt", "gone.py"),
    )
    files: dict[str, bytes | str] = {"src/a.py": "x = 1\n", "src/notes.txt": "n\n"}
    reader = FakeCodeReader([FakeRepo(spec=repo_spec, files=files, commits=[commit])])
    [whole] = reader.recent_changes(REPO)
    assert whole.files == ("src/a.py", "gone.py")  # deleted files stay; excluded go
    [under] = reader.recent_changes(REPO, "src")  # a directory holding visible files
    assert under.files == ("src/a.py",)
    with pytest.raises(PathNotAllowedError):
        reader.recent_changes(REPO, "docs")


def test_search_deadline_already_passed() -> None:
    reader = FakeCodeReader([fake_repo()], limits=CodeLimits(search_timeout_s=0.0))
    with pytest.raises(QueryTimeoutError, match="path_glob"):
        reader.search(REPO, "def ")


def test_empty_redaction_secret_rejected() -> None:
    with pytest.raises(ValueError):
        FakeCodeReader([fake_repo()], redaction_secret=b"")
