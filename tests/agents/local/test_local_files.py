"""Firstline's own Read, Grep and Glob: confinement, formats, limits and argument handling."""

from __future__ import annotations

import itertools
import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from firstline.agents.local import files
from firstline.agents.local.files import (
    FILE_TOOL_SPECS,
    GLOB_MAX,
    GREP_MAX_FILE_BYTES,
    LINE_MAX_CHARS,
    FileTools,
)
from firstline.ports.agent import ToolError
from firstline.safety.textfile import split_lines

MAX = 100_000
TIME_NOTE = "[search stopped at the time limit; results are partial]"
SIZE_NOTE = "[stopped at the size limit; results are partial]"


def tools(root: Path, **kw: object) -> FileTools:
    return FileTools(root, max_chars=MAX, **kw)  # type: ignore[arg-type]


def ticking() -> Callable[[], float]:
    """A clock that moves one second on every call."""
    ticks = itertools.count()
    return lambda: float(next(ticks))


def put(root: Path, rel: str, text: str | bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "snap"
    r.mkdir()
    return r


def test_specs_are_strict_and_named() -> None:
    assert [s.name for s in FILE_TOOL_SPECS] == ["Read", "Grep", "Glob"]
    assert all(s.strict and s.input_schema is not None for s in FILE_TOOL_SPECS)
    props = {s.name: set(s.input_schema["properties"]) for s in FILE_TOOL_SPECS if s.input_schema}
    assert props["Read"] == {"file_path", "offset", "limit"}
    assert props["Grep"] == {"pattern", "path", "glob", "output_mode", "context", "head_limit"}
    assert props["Glob"] == {"pattern", "path"}


# --- confinement ---------------------------------------------------------------------------


def test_read_escapes_refused(root: Path, tmp_path: Path) -> None:
    outside = put(tmp_path, "outside.txt", "secret\n")
    (root / "link").symlink_to("/etc")
    (root / "flink").symlink_to(outside)
    t = tools(root)
    for arg in (str(outside), "link/hosts", "link/passwd", "flink", "../outside.txt"):
        with pytest.raises(ToolError) as e:
            t.read({"file_path": arg})
        assert arg not in str(e.value)
    with pytest.raises(ToolError):
        t.grep({"pattern": "x", "path": "link"})
    with pytest.raises(ToolError):
        t.glob({"pattern": "*", "path": str(tmp_path)})


def test_read_follows_symlink_inside_root(root: Path) -> None:
    put(root, "a.txt", "hi\n")
    (root / "b.txt").symlink_to("a.txt")
    assert tools(root).read({"file_path": "b.txt"}).startswith("     1\thi")


def test_symlink_to_denied_file_refused(root: Path) -> None:
    put(root, ".env", "K=v\n")
    (root / "notes.txt").symlink_to(".env")
    with pytest.raises(ToolError):
        tools(root).read({"file_path": "notes.txt"})


def test_directory_and_missing_file(root: Path) -> None:
    (root / "d").mkdir()
    t = tools(root)
    for arg in ("d", "nope.txt", "d/nope"):
        with pytest.raises(ToolError):
            t.read({"file_path": arg})
    fifo = root / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ToolError):
        t.read({"file_path": "fifo"})


def test_absolute_path_checked_as_written(root: Path, tmp_path: Path) -> None:
    """A deny-listed directory name that is a symlink to an allowed directory is refused
    when the path is written absolute, as when it is written relative. The root may be
    spelled unresolved, as /var is for /private/var on macOS."""
    put(root, "real/a.txt", "hello\n")
    (root / "secrets").symlink_to("real")
    (tmp_path / "alias").symlink_to(tmp_path)  # another spelling of the root's parent
    unresolved = tmp_path / "alias" / "snap"
    for t in (tools(root), tools(unresolved)):
        with pytest.raises(ToolError):
            t.read({"file_path": "secrets/a.txt"})
        for spelled in (root, unresolved):
            assert t.read({"file_path": f"{spelled}/real/a.txt"}) == "     1\thello"
            assert t.read({"file_path": f"{spelled}/./real//a.txt"}) == "     1\thello"
            assert t.grep({"pattern": "hello", "path": str(spelled)}) == "real/a.txt"
            assert t.glob({"pattern": "*.txt", "path": f"{spelled}/real"}) == "real/a.txt"
            denied = f"{spelled}/secrets"
            for call, args in (
                (t.read, {"file_path": f"{denied}/a.txt"}),
                (t.grep, {"pattern": "hello", "path": denied}),
                (t.grep, {"pattern": "hello", "path": f"{denied}/a.txt"}),
                (t.glob, {"pattern": "*", "path": denied}),
            ):
                with pytest.raises(ToolError) as e:
                    call(args)
                assert str(e.value) == "path is outside the working tree or not allowed"
            # ".." is refused in an absolute path as in a relative one.
            with pytest.raises(ToolError):
                t.read({"file_path": f"{spelled}/real/../real/a.txt"})


def test_absolute_path_must_be_written_under_the_root(root: Path, tmp_path: Path) -> None:
    """A path that reaches the tree only through a link outside it is refused."""
    put(root, "real/a.txt", "hello\n")
    (tmp_path / "side").symlink_to(root / "real")
    with pytest.raises(ToolError):
        tools(root).read({"file_path": str(tmp_path / "side" / "a.txt")})


def test_denied_path_refused(root: Path) -> None:
    put(root, ".env", "K=v\n")
    put(root, "sub/.aws/config", "x\n")
    t = tools(root)
    with pytest.raises(ToolError):
        t.read({"file_path": ".env"})
    with pytest.raises(ToolError):
        t.read({"file_path": "sub/.aws/config"})
    with pytest.raises(ToolError):
        t.grep({"pattern": "x", "path": "sub/.aws"})
    assert t.grep({"pattern": "K"}) == "No matches found."
    assert t.glob({"pattern": "*"}) == "No files found."


@pytest.mark.parametrize("key", ["pages", "-i", "type", "multiline", "bogus"])
def test_unexpected_argument_refused(root: Path, key: str) -> None:
    put(root, "a.txt", "x\n")
    t = tools(root)
    for call, args in (
        (t.read, {"file_path": "a.txt"}),
        (t.grep, {"pattern": "x"}),
        (t.glob, {"pattern": "*"}),
    ):
        with pytest.raises(ToolError) as e:
            call({**args, key: 1})
        if key != "bogus":
            assert key in str(e.value)
        else:
            assert "bogus" not in str(e.value)


# --- Read ----------------------------------------------------------------------------------


def test_read_numbering_offset_limit(root: Path) -> None:
    put(root, "a.txt", "".join(f"line{i}\n" for i in range(1, 11)))
    t = tools(root)
    assert t.read({"file_path": "a.txt", "offset": 3, "limit": 2}) == (
        "     3\tline3\n     4\tline4\n"
        "[showing lines 3-4 of 10; call Read with offset=5 to read on]"
    )
    full = t.read({"file_path": str(root / "a.txt")})
    assert full.splitlines()[0] == "     1\tline1"
    assert full.splitlines()[-1] == "    10\tline10"
    assert "[showing" not in full
    assert "past the end" in t.read({"file_path": "a.txt", "offset": 99})
    put(root, "empty.txt", "")
    assert "empty" in tools(root).read({"file_path": "empty.txt"})


def test_read_one_huge_line_cut_not_withheld(root: Path) -> None:
    put(root, "min.js", "x" * 50_000)
    out = tools(root).read({"file_path": "min.js"})
    assert out.startswith("     1\t" + "x" * LINE_MAX_CHARS)
    assert "…[line cut]" in out
    assert len(out) < LINE_MAX_CHARS + 100


def test_read_crlf_bom_no_final_newline_numbering_matches_split_lines(root: Path) -> None:
    raw = b"\xef\xbb\xbfalpha\r\nbeta\r\n\r\ngamma\xff"
    put(root, "w.txt", raw)
    lines = split_lines(raw.decode("utf-8", errors="replace").removeprefix("\ufeff"))
    t = tools(root)
    out = t.read({"file_path": "w.txt"}).splitlines()
    assert out == [f"{i:>6}\t{ln}" for i, ln in enumerate(lines, 1)]
    assert out[0] == "     1\talpha"
    content = t.grep({"pattern": ".", "output_mode": "content"}).splitlines()
    assert content == [f"w.txt:{i}:{ln}" for i, ln in enumerate(lines, 1) if ln]
    # A trailing newline adds no line.
    put(root, "x.txt", "a\nb\n")
    assert len(tools(root).read({"file_path": "x.txt"}).splitlines()) == 2


def test_read_refuses_a_file_over_read_max_bytes(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file past READ_MAX_BYTES is refused rather than loaded whole to number its lines."""
    monkeypatch.setattr(files, "READ_MAX_BYTES", 16)
    put(root, "small.txt", "x" * 16)
    put(root, "big.txt", "x" * 17)
    assert tools(root).read({"file_path": "small.txt"}) == "     1\t" + "x" * 16
    with pytest.raises(ToolError) as e:
        tools(root).read({"file_path": "big.txt"})
    assert str(e.value) == "file is too large to read"


def test_read_binary_refused(root: Path) -> None:
    put(root, "b.bin", b"ab\0cd")
    with pytest.raises(ToolError):
        tools(root).read({"file_path": "b.bin"})


def test_read_stops_before_max_chars_with_resume_note(root: Path) -> None:
    put(root, "a.txt", "".join(f"{'y' * 90}\n" for _ in range(100)))
    t = FileTools(root, max_chars=1000)
    out = t.read({"file_path": "a.txt"})
    assert len(out) <= 1000
    note = out.splitlines()[-1]
    assert note.startswith("[showing lines 1-") and "of 100" in note
    b = int(note.split("-")[1].split(" ")[0])
    assert f"offset={b + 1}" in note
    assert out.count("\n") == b  # b numbered lines plus the note


def test_read_caps_at_2000_lines(root: Path) -> None:
    put(root, "a.txt", "x\n" * 2500)
    out = tools(root).read({"file_path": "a.txt", "limit": 10**9})
    assert (
        out.splitlines()[-1]
        == "[showing lines 1-2000 of 2500; call Read with offset=2001 to read on]"
    )


# --- arguments -----------------------------------------------------------------------------


_ALL = "     1\tone\n     2\ttwo"
_FIRST = "     1\tone\n[showing lines 1-1 of 2; call Read with offset=2 to read on]"
_PAST = "[offset is past the end; the file has 2 lines]"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # A wrongly typed number (a bool included) or a null is the default...
        ({"limit": "abc"}, _ALL),
        ({"limit": True}, _ALL),
        ({"limit": 1.5}, _ALL),
        ({"limit": None}, _ALL),
        ({"limit": [1]}, _ALL),
        ({"offset": "abc"}, _ALL),
        ({"offset": None}, _ALL),
        ({"offset": {"a": 1}}, _ALL),
        # ...and an out-of-range one is clamped: limit to 1..2000, offset to 1 and up.
        ({"limit": -5}, _FIRST),
        ({"limit": 0}, _FIRST),
        ({"limit": 10**9}, _ALL),
        ({"offset": -5}, _ALL),
        ({"offset": 0}, _ALL),
        ({"offset": 10**30}, _PAST),
    ],
)
def test_wrong_typed_and_out_of_range_args_read(
    root: Path, args: dict[str, object], expected: str
) -> None:
    put(root, "a.txt", "one\ntwo\n")
    assert tools(root).read({"file_path": "a.txt", **args}) == expected


@pytest.mark.parametrize(
    ("head_limit", "shown"),
    [(10**9, 500), (-1, 1), (0, 1), ("x", 100), (True, 100), (None, 100)],
)
def test_grep_head_limit_default_or_clamp(root: Path, head_limit: object, shown: int) -> None:
    put(root, "c.txt", "hit\n" * 600)
    out = tools(root).grep({"pattern": "hit", "output_mode": "content", "head_limit": head_limit})
    lines = out.splitlines()
    assert len(lines) == shown + 1 and lines[-1] == f"[stopped at head_limit={shown}]"


@pytest.mark.parametrize(
    ("context", "around"),
    [(True, 0), (-3, 0), ("2", 0), (None, 0), (10**9, 10)],
)
def test_grep_context_default_or_clamp(root: Path, context: object, around: int) -> None:
    put(root, "b.txt", "".join(f"line{i}\n" for i in range(1, 31)))
    out = tools(root).grep({"pattern": "line15$", "output_mode": "content", "context": context})
    expected = [
        f"b.txt:{i}:line{i}" if i == 15 else f"b.txt-{i}-line{i}"
        for i in range(15 - around, 15 + around + 1)
    ]
    assert out.splitlines() == expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"output_mode": None}, "a.txt"),  # the default mode, files_with_matches
        ({"output_mode": 5}, "a.txt"),
        ({"glob": None}, "a.txt:1:one"),
        ({"glob": ""}, "a.txt:1:one"),
        ({"path": None}, "a.txt:1:one"),
        ({"path": ""}, "a.txt:1:one"),
        ({"glob": 3}, ToolError("glob must be a string")),
        ({"path": 5}, ToolError("path must be a string")),
    ],
)
def test_wrong_typed_and_empty_args_grep(
    root: Path, args: dict[str, object], expected: str | ToolError
) -> None:
    put(root, "a.txt", "one\ntwo\n")
    call = {"pattern": "one", "output_mode": "content", **args}
    if isinstance(expected, ToolError):
        with pytest.raises(ToolError) as e:
            tools(root).grep(call)
        assert str(e.value) == str(expected)
    else:
        assert tools(root).grep(call) == expected


@pytest.mark.parametrize(
    "call,args",
    [
        ("read", {}),
        ("read", {"file_path": None}),
        ("read", {"file_path": 5}),
        ("read", {"file_path": ""}),
        ("read", {"file_path": "a\0b"}),
        ("read", {"file_path": "a" * 5000}),
        ("grep", {}),
        ("grep", {"pattern": 5}),
        ("grep", {"pattern": ""}),
        ("grep", {"pattern": "x" * 1001}),
        ("grep", {"pattern": "(["}),
        ("grep", {"pattern": "x", "output_mode": "nope"}),
        ("grep", {"pattern": "x", "path": "a\0b"}),
        ("glob", {}),
        ("glob", {"pattern": 5}),
        ("glob", {"pattern": ""}),
        ("glob", {"pattern": "../*"}),
        ("glob", {"pattern": "*", "path": "a.txt"}),
    ],
)
def test_bad_arguments_refused_with_tool_error(
    root: Path, call: str, args: dict[str, object]
) -> None:
    put(root, "a.txt", "x\n")
    with pytest.raises(ToolError):
        getattr(tools(root), call)(args)


# --- Grep ----------------------------------------------------------------------------------


def test_grep_modes_and_context(root: Path) -> None:
    put(root, "src/a.py", "one\nTARGET\nthree\nfour\nfive\nTARGET\n")
    put(root, "src/b.py", "nothing\n")
    put(root, "c.txt", "TARGET\n")
    t = tools(root)
    assert t.grep({"pattern": "TARGET"}).splitlines() == ["c.txt", "src/a.py"]
    assert t.grep({"pattern": "TARGET", "output_mode": "count"}).splitlines() == [
        "c.txt:1",
        "src/a.py:2",
    ]
    assert t.grep({"pattern": "TARGET", "output_mode": "content", "glob": "*.py"}).splitlines() == [
        "src/a.py:2:TARGET",
        "src/a.py:6:TARGET",
    ]
    out = t.grep({"pattern": "TARGET", "output_mode": "content", "path": "src", "context": 1})
    assert out.splitlines() == [
        "src/a.py-1-one",
        "src/a.py:2:TARGET",
        "src/a.py-3-three",
        "--",
        "src/a.py-5-five",
        "src/a.py:6:TARGET",
    ]
    merged = t.grep({"pattern": "TARGET", "output_mode": "content", "context": 2, "path": "src"})
    assert "--" not in merged.splitlines()
    assert t.grep({"pattern": "zzz"}) == "No matches found."
    assert t.grep({"pattern": "TARGET", "path": "c.txt"}) == "c.txt"


def test_grep_case_insensitive_inline_flag(root: Path) -> None:
    put(root, "a.txt", "Hello\n")
    t = tools(root)
    assert t.grep({"pattern": "hello"}) == "No matches found."
    assert t.grep({"pattern": "(?i)hello"}) == "a.txt"


def test_grep_skips_binary_and_large_files(root: Path) -> None:
    put(root, "bin.dat", b"x\0needle\n")
    put(root, "big.txt", b"needle\n" + b"y" * GREP_MAX_FILE_BYTES)
    put(root, "ok.txt", "needle\n")
    assert tools(root).grep({"pattern": "needle"}) == "ok.txt"


def test_grep_head_limit(root: Path) -> None:
    for i in range(5):
        put(root, f"f{i}.txt", "hit\nhit\n")
    t = tools(root)
    out = t.grep({"pattern": "hit", "head_limit": 2})
    assert out.splitlines() == ["f0.txt", "f1.txt", "[stopped at head_limit=2]"]
    out = t.grep({"pattern": "hit", "output_mode": "content", "head_limit": 3})
    assert out.splitlines()[-1] == "[stopped at head_limit=3]"
    assert len(out.splitlines()) == 4
    exact = t.grep({"pattern": "hit", "head_limit": 5})
    assert "stopped" not in exact
    big = tools(root).grep({"pattern": "hit", "head_limit": 10**9, "output_mode": "count"})
    assert "stopped" not in big


def test_grep_costly_regex_refused(root: Path) -> None:
    put(root, "a.txt", "a\n")
    with pytest.raises(ToolError):
        tools(root).grep({"pattern": "a{1000000}"})


def test_grep_catastrophic_pattern_stops_at_deadline(root: Path) -> None:
    put(root, "a.txt", "a" * 100_000 + "b\n")
    t = tools(root, grep_deadline_s=0.2)
    start = time.monotonic()
    out = t.grep({"pattern": "(a+)+$"})
    assert time.monotonic() - start < 2
    assert out.endswith("[search stopped at the time limit; results are partial]")


def test_grep_deadline_partial(root: Path) -> None:
    for name in "abc":
        put(root, f"{name}.txt", "hit\n")
    calls = iter(range(1000))

    def clock() -> float:
        # Call 0 sets the deadline; each file then makes three calls (the walk's check at
        # its entry, its own check and its line).
        return 0.0 if next(calls) < 4 else 100.0

    out = tools(root, grep_deadline_s=10.0, clock=clock).grep({"pattern": "hit"})
    assert out.splitlines() == [
        "a.txt",
        "[search stopped at the time limit; results are partial]",
    ]


def test_walk_stops_at_deadline_before_any_file(root: Path) -> None:
    """A walk that yields no file before the deadline still stops at it, for Grep and Glob."""
    deep = "/".join(f"d{i}" for i in range(30))
    put(root, f"{deep}/needle.txt", "needle\n")
    for i in range(30):
        put(root, f"flat/f{i:02}.txt", "needle\n")
    found = tools(root)
    assert found.grep({"pattern": "needle", "path": "d0"}) == f"{deep}/needle.txt"
    assert found.glob({"pattern": "*.txt", "path": "d0"}) == f"{deep}/needle.txt"
    assert found.grep({"pattern": "needle", "glob": "*.py"}) == "No matches found."
    t = tools(root, grep_deadline_s=5.0, clock=ticking())
    assert t.grep({"pattern": "needle", "path": "d0"}) == TIME_NOTE
    t = tools(root, grep_deadline_s=5.0, clock=ticking())
    assert t.glob({"pattern": "*.txt", "path": "d0"}) == TIME_NOTE
    t = tools(root, grep_deadline_s=5.0, clock=ticking())
    assert t.grep({"pattern": "needle", "glob": "*.py"}) == TIME_NOTE


def test_glob_partial_at_deadline(root: Path) -> None:
    for name in "abcdef":
        put(root, f"{name}.txt", "x\n")
    # Call 0 sets the deadline; the walk checks the clock once per entry.
    out = tools(root, grep_deadline_s=3.0, clock=ticking()).glob({"pattern": "*.txt"})
    assert out.splitlines() == ["a.txt", "b.txt", TIME_NOTE]


def test_grep_never_follows_symlinks(root: Path, tmp_path: Path) -> None:
    put(tmp_path, "outside/o.txt", "needle\n")
    put(root, "real/r.txt", "needle\n")
    (root / "dirlink").symlink_to(tmp_path / "outside")
    (root / "filelink.txt").symlink_to(tmp_path / "outside" / "o.txt")
    (root / "inlink").symlink_to("real")
    assert tools(root).grep({"pattern": "needle"}) == "real/r.txt"
    assert tools(root).glob({"pattern": "*.txt"}) == "real/r.txt"


def test_grep_long_match_line_cut(root: Path) -> None:
    put(root, "a.txt", "needle" + "z" * 5000 + "\n")
    out = tools(root).grep({"pattern": "needle", "output_mode": "content"})
    assert out.endswith("…[line cut]") and len(out) < LINE_MAX_CHARS + 100


def test_grep_one_match_line_longer_than_the_budget_is_cut_to_fit(root: Path) -> None:
    put(root, "a.txt", "needle" + "z" * 5000 + "\n")
    out = FileTools(root, max_chars=1000).grep({"pattern": "needle", "output_mode": "content"})
    first, note = out.splitlines()
    assert first.startswith("a.txt:1:needlezzz") and first.endswith("…[line cut]")
    assert note == SIZE_NOTE
    assert len(out) <= 1000


def test_grep_context_cut_before_its_match_shows_the_match(root: Path) -> None:
    """Long context lines that fill the budget before the match line give way to it."""
    text = "".join(("needle" if n == 15 else "c") + "x" * 1990 + "\n" for n in range(1, 31))
    put(root, "a.txt", text)
    t = FileTools(root, max_chars=10_000)
    out = t.grep({"pattern": "needle", "output_mode": "content", "context": 10})
    assert out.splitlines() == [f"a.txt:15:needle{'x' * 1990}", SIZE_NOTE]


def test_grep_cut_group_ends_at_its_last_match_line(root: Path) -> None:
    """A group cut by the budget drops the lines after its last match line that fits."""
    text = "".join(f"{'needle' if n in (20, 22) else 'c'}{n:02}{'x' * 92}\n" for n in range(1, 41))
    put(root, "a.txt", text)
    lines = split_lines(text)
    # Rows are 9 + 100 characters: lines 10 to 24 fit in 1800 less the note room, 25 does not.
    out = FileTools(root, max_chars=1800).grep(
        {"pattern": "needle", "output_mode": "content", "context": 10}
    )
    mark = {20: ":", 22: ":"}
    assert out.splitlines() == [
        f"a.txt{mark.get(n, '-')}{n}{mark.get(n, '-')}{lines[n - 1]}" for n in range(10, 23)
    ] + [SIZE_NOTE]


def test_grep_control_chars_in_names_are_escaped(root: Path) -> None:
    put(root, "a\nb.txt", "needle\n")
    out = tools(root).grep({"pattern": "needle"})
    assert "\n" not in out and "a\\nb.txt" in out


# --- Glob ----------------------------------------------------------------------------------


def test_glob_basename_any_depth_and_double_star(root: Path) -> None:
    for rel in ("a.py", "src/b.py", "src/deep/c.py", "src/d.txt", "docs/e.py"):
        put(root, rel, "x\n")
    t = tools(root)
    assert t.glob({"pattern": "*.py"}).splitlines() == [
        "a.py",
        "docs/e.py",
        "src/b.py",
        "src/deep/c.py",
    ]
    assert t.glob({"pattern": "src/**/*.py"}).splitlines() == ["src/b.py", "src/deep/c.py"]
    assert t.glob({"pattern": "*.py", "path": "src"}).splitlines() == [
        "src/b.py",
        "src/deep/c.py",
    ]
    assert t.glob({"pattern": "*.rs"}) == "No files found."


def test_glob_cap_and_order(root: Path) -> None:
    for i in range(GLOB_MAX + 7):
        put(root, f"d/f{i:04}.txt", "x\n")
    lines = tools(root).glob({"pattern": "*.txt"}).splitlines()
    assert lines[:-1] == [f"d/f{i:04}.txt" for i in range(GLOB_MAX)]
    assert lines[-1] == "[7 more not shown]"


def test_glob_output_respects_max_chars(root: Path) -> None:
    names = [f"d/{'n' * 60}{i:02}.txt" for i in range(50)]
    for name in names:
        put(root, name, "x\n")
    out = FileTools(root, max_chars=1000).glob({"pattern": "*.txt"})
    lines = out.splitlines()
    shown = len(lines) - 1
    assert len(out) <= 1000 and 0 < shown < 50
    assert lines[:-1] == names[:shown]
    assert lines[-1] == f"[{50 - shown} more not shown]"


def test_grep_output_respects_max_chars(root: Path) -> None:
    for i in range(50):
        put(root, f"{'n' * 60}{i}.txt", "hit\n")
    out = FileTools(root, max_chars=500).grep({"pattern": "hit"})
    assert len(out) <= 500 and "[stopped at the size limit" in out


def test_grep_content_fills_size_budget_line_by_line(root: Path) -> None:
    big = "".join(f"hit{i:03} {'q' * 250}\n" for i in range(150))
    put(root, "b_big.txt", big)
    t = FileTools(root, max_chars=20_000)
    out = t.grep({"pattern": "hit", "output_mode": "content", "head_limit": 500})
    lines = out.splitlines()
    assert len(out) <= 20_000
    assert lines[0].startswith("b_big.txt:1:hit000")
    assert lines[-1] == "[stopped at the size limit; results are partial]"
    assert 30 < len(lines) < 100
    put(root, "a_small.txt", "hit small\n")
    out = t.grep({"pattern": "hit", "output_mode": "content", "head_limit": 500})
    lines = out.splitlines()
    assert lines[0] == "a_small.txt:1:hit small"
    assert lines[1].startswith("b_big.txt:1:hit000")
    assert len(out) <= 20_000 and lines[-1].startswith("[stopped at the size")
