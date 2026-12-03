from __future__ import annotations

from collections.abc import Sequence

import pytest

from firstline.engine.fix_rules import (
    FIXED_DENY,
    MANIFESTS,
    PathRules,
    branch_name,
    check_change,
    hunks,
    slug,
    text_refusal,
)
from firstline.ports.codehost import Change, FileChange, Hunk

SHA = "b" * 40
AWS_KEY = "AKIAABCDEFGHIJKLMNOP"  # synthetic; allowlisted in .gitleaks.toml


def _concrete(pattern: str) -> str:
    return pattern.replace("**/", "sub/").replace("**", "x").replace("*", "x")


RULES = PathRules(paths=("**",), allow_manifests=False)


@pytest.mark.parametrize("pattern", FIXED_DENY)
def test_path_rules_fixed_deny(pattern: str) -> None:
    assert RULES.refusal(_concrete(pattern)) is not None


def test_nested_codeowners_and_case_variants_denied() -> None:
    assert RULES.refusal("docs/CODEOWNERS") is not None
    assert RULES.refusal(".GITHUB/workflows/x.yml") is not None
    assert RULES.refusal("a/Jenkinsfile") is not None
    assert RULES.refusal("Jenkinsfile") is not None


def test_secret_deny_list_applies() -> None:
    assert RULES.refusal("config/.env") is not None
    assert RULES.refusal("src/app.py") is None


def test_manifests_denied_unless_allowed() -> None:
    allow = PathRules(paths=("**",), allow_manifests=True)
    for pattern in MANIFESTS:
        for path in (_concrete(pattern), "pkg/" + _concrete(pattern)):
            assert RULES.refusal(path) is not None, path
            assert allow.refusal(path) is None, path
    assert RULES.refusal("Package.JSON") is not None
    # CI files stay denied even when manifests are allowed
    assert allow.refusal(".github/workflows/ci.yml") is not None


def test_paths_globs_limit() -> None:
    rules = PathRules(paths=("src/**",), allow_manifests=False)
    assert rules.refusal("src/a/b.py") is None
    assert rules.refusal("tests/a.py") is not None


@pytest.mark.parametrize("path", ["a/../b", "/etc/x", "a\\b", "./a.py", "a//b.py", ""])
def test_unclean_path_refused(path: str) -> None:
    assert RULES.refusal(path) is not None


def test_text_refusal_placeholder_original_and_secret() -> None:
    originals = frozenset({"Hunter2Original"})
    assert text_refusal("x = 1", originals) is None
    assert text_refusal("to <EMAIL_ab12cd>", originals) is not None
    assert text_refusal("v = 'hunter2original'", originals) is not None
    assert text_refusal(f'key = "{AWS_KEY}"', originals) is not None
    assert text_refusal("mail jane.doe@acme.example", originals) is not None


def test_text_refusal_ip_and_redaction_markers() -> None:
    assert text_refusal("host = '10.20.30.40'", frozenset()) is not None
    assert text_refusal("x = '<REDACTED_CREDENTIAL>'", frozenset()) is not None
    assert text_refusal("x = '<REDACTED_PRIVATE_KEY>'", frozenset()) is not None
    assert text_refusal("x = '<REDACTED_OTHER>'", frozenset()) is not None


def test_text_refusal_allows_links_and_at_signs_in_code() -> None:
    assert text_refusal("# see https://example.com/docs", frozenset()) is None
    assert text_refusal("@dataclass\nclass A: ...", frozenset()) is None
    assert text_refusal("note @here and <@U123ABC>", frozenset()) is None


def _apply(base: Sequence[str], hs: Sequence[Hunk]) -> list[str]:
    out = list(base)
    for h in sorted(hs, key=lambda h: h.start, reverse=True):
        out[h.start - 1 : h.start - 1 + len(h.old)] = h.new
    return out


@pytest.mark.parametrize(
    ("base", "new"),
    [
        (["a", "b", "c"], ["a", "B", "c"]),
        (["a", "b", "c"], ["x", "a", "b", "c", "y"]),
        (["a", "b", "c", "d"], ["a", "d"]),
        (["a", "b"], []),
        ([], ["a", "b"]),
        (["a", "b", "c", "d", "e"], ["a", "q", "c", "d", "z", "w"]),
        (["a"], ["a"]),
    ],
)
def test_hunks_modify_insert_delete_roundtrip(base: list[str], new: list[str]) -> None:
    hs = hunks(base, new)
    assert _apply(base, hs) == new
    if base == new:
        assert hs == []
    assert all(h.start >= 1 for h in hs)


def _modify(path: str, start: int, old: list[str], new: list[str]) -> FileChange:
    return FileChange(path=path, action="modify", hunks=[Hunk(start=start, old=old, new=new)])


def _check(change: Change, **over: object) -> list[str]:
    kwargs: dict[str, object] = {
        "protected": lambda _p, _n: False,
        "rules": RULES,
        "real_paths": frozenset({"a.py"}),
        "max_files": 10,
        "max_changed_lines": 300,
        "originals": frozenset(),
    }
    kwargs.update(over)
    return check_change(change, **kwargs)  # type: ignore[arg-type]


def _chg(*files: FileChange) -> Change:
    return Change(repo="acme", base_commit=SHA, files=list(files))


def test_check_change_clean() -> None:
    assert _check(_chg(_modify("a.py", 2, ["x"], ["y"]))) == []


def test_check_change_protected_line() -> None:
    change = _chg(_modify("a.py", 3, ["x", "y"], ["z"]))
    reasons = _check(change, protected=lambda p, n: p == "a.py" and n == 4)
    assert len(reasons) == 1 and "a.py" in reasons[0] and "4" in reasons[0]
    # a pure insert touches no existing line
    ins = _chg(_modify("a.py", 4, [], ["new"]))
    assert _check(ins, protected=lambda _p, _n: True) == []


def test_check_change_added_text_rules() -> None:
    reasons = _check(_chg(_modify("a.py", 1, ["x"], ["k = '<EMAIL_ab12cd>'"])))
    assert reasons


def test_check_change_create_existing_real_path() -> None:
    new = FileChange(path="a.py", action="create", hunks=[Hunk(start=1, old=[], new=["x"])])
    assert _check(_chg(new))
    # the real repo is compared case-insensitively
    upper = FileChange(path="A.py", action="create", hunks=[Hunk(start=1, old=[], new=["x"])])
    assert _check(_chg(upper))
    fresh = FileChange(path="b.py", action="create", hunks=[Hunk(start=1, old=[], new=["x"])])
    assert _check(_chg(fresh)) == []


def test_check_change_create_shape() -> None:
    bad = FileChange(path="b.py", action="create", hunks=[Hunk(start=2, old=[], new=["x"])])
    assert _check(_chg(bad))
    bad2 = FileChange(path="b.py", action="create", hunks=[Hunk(start=1, old=["q"], new=["x"])])
    assert _check(_chg(bad2))


def test_check_change_path_rules_and_duplicates() -> None:
    assert _check(_chg(_modify(".github/workflows/x.yml", 1, ["a"], ["b"])))
    assert _check(_chg(_modify("a.py", 1, ["a"], ["b"]), _modify("a.py", 5, ["a"], ["b"])))


def test_check_change_bad_hunks() -> None:
    overlapping = FileChange(
        path="a.py",
        action="modify",
        hunks=[Hunk(start=1, old=["a", "b"], new=["x"]), Hunk(start=2, old=["b"], new=["y"])],
    )
    assert _check(_chg(overlapping))
    assert _check(_chg(FileChange(path="a.py", action="modify", hunks=[])))


def test_check_change_caps() -> None:
    files = [_modify(f"f{i}.py", 1, ["a"], ["b"]) for i in range(11)]
    assert _check(_chg(*files)) != []
    assert _check(_chg(*files[:10])) == []
    big = _modify("a.py", 1, ["o"] * 150, ["n"] * 151)  # 301 changed lines
    assert _check(_chg(big)) != []
    assert _check(_chg(_modify("a.py", 1, ["o"] * 150, ["n"] * 150))) == []


def test_slug_and_branch_name() -> None:
    assert slug("SUP-5") == "sup-5"
    assert slug("  Weird__Key / 12!! ") == "weird-key-12"
    assert slug("x" * 100) == "x" * 40
    assert slug("!!!") == "ticket"
    assert branch_name("SUP-5", "0123456789ab") == "firstline/sup-5-01234567"


def test_text_refusal_rewritten_originals() -> None:
    assert text_refusal("p = '4155550132'", frozenset({"415-555-0132"})) is not None
    assert text_refusal("v = 'Hunter​2Original'", frozenset({"Hunter2Original"})) is not None


@pytest.mark.parametrize(
    "path",
    [
        "src/jane.doe@acme.example.py",
        "src/<EMAIL_ab12cd>.py",
        f"src/{AWS_KEY}.py",
        "src/Hunter2Original.py",
        "src/10.20.30.40.py",
    ],
)
def test_check_change_create_path_text_refused(path: str) -> None:
    new = FileChange(path=path, action="create", hunks=[Hunk(start=1, old=[], new=["x"])])
    reasons = _check(_chg(new), originals=frozenset({"Hunter2Original"}))
    assert any("path" in r for r in reasons)
    assert all("jane.doe" not in r.split(": path ", 1)[-1] for r in reasons)


def test_check_change_refused_create_path_never_echoed() -> None:
    secret_path = "src/jane.doe@acme.example.py"
    new = FileChange(path=secret_path, action="create", hunks=[Hunk(start=1, old=[], new=["x"])])
    ok = FileChange(path="b.py", action="create", hunks=[Hunk(start=1, old=[], new=["x"])])
    reasons = _check(Change(repo="r", base_commit=SHA, files=[ok, new, new]))
    assert reasons and all("jane.doe" not in r and "acme.example" not in r for r in reasons)
    assert any("<new file #2>" in r for r in reasons)
    assert not any("listed more than once" in r for r in reasons)


def test_check_change_create_over_directory_or_under_file() -> None:
    new = lambda p: FileChange(  # noqa: E731
        path=p, action="create", hunks=[Hunk(start=1, old=[], new=["x"])]
    )
    real = frozenset({"vendor/lib/x.go", "data/blob.bin"})
    assert _check(_chg(new("vendor")), real_paths=real)
    assert _check(_chg(new("Vendor/lib")), real_paths=real)
    assert _check(_chg(new("data/blob.bin/x.py")), real_paths=real)
    assert _check(_chg(new("vendor/other.go")), real_paths=real) == []
