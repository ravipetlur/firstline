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
    validate_spec,
)
from firstline.ports.agent import FixSpec, PlannedChange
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


# -- validate_spec -------------------------------------------------------------------------

SNAP_FILES = frozenset({"src/app.py", "tests/test_app.py"})
SPEC_REAL = SNAP_FILES | frozenset({"assets/logo.png", "src/pkg/__init__.py", ".env"})
TICKET = (
    "Since the deploy on Monday every webhook delivery to our endpoint fails after the first "
    "attempt and nothing is retried at all, please help"
)
ORIGINAL = "jane.doe@acme.example"


def _plan(path: str, action: str = "modify", what: str = "Tighten the retry loop") -> PlannedChange:
    return PlannedChange.model_validate({"path": path, "action": action, "what": what})


def _fix_spec(*changes: PlannedChange, **over: object) -> FixSpec:
    data: dict[str, object] = {
        "title": "Keep the retry counter across passes",
        "problem": "The counter is reset inside the loop, so only one attempt runs.",
        "change": list(changes) or [_plan("src/app.py")],
        "tests": ["tests/test_app.py passes"],
    }
    data.update(over)
    return FixSpec.model_validate(data)


def _validate(spec: FixSpec, **over: object) -> list[str]:
    kwargs: dict[str, object] = {
        "snapshot_files": SNAP_FILES,
        "real_paths": SPEC_REAL,
        "rules": RULES,
        "max_files": 10,
        "ticket_texts": [TICKET],
        "originals": frozenset({ORIGINAL}),
        "allowed_hosts": frozenset({"example.com"}),
    }
    kwargs.update(over)
    return validate_spec(spec, **kwargs)  # type: ignore[arg-type]


def test_validate_spec_clean_spec_passes() -> None:
    spec = _fix_spec(
        _plan("src/app.py"),
        _plan("tests/test_retry.py", "create", "Cover three attempts"),
        risks=["See https://docs.example.com/retries for the policy"],
    )
    assert _validate(spec) == []


def test_validate_spec_modify_needs_a_snapshot_file() -> None:
    reasons = _validate(_fix_spec(_plan("src/missing.py"), _plan("assets/logo.png")))
    assert reasons == [
        "src/missing.py: not a file in the snapshot",
        "assets/logo.png: not a file in the snapshot",
    ]


def test_validate_spec_create_must_be_new() -> None:
    reasons = _validate(
        _fix_spec(
            _plan("src/app.py", "create"),
            _plan("src/pkg", "create"),
            _plan("src/app.py/extra.py", "create"),
            _plan("src/new.py", "create"),
        )
    )
    assert reasons == [
        "src/app.py: file already exists in the repo",
        "src/pkg: path is a directory in the repo",
        "src/app.py/extra.py: a parent of this path is a file in the repo",
    ]
    # Existence is casefolded too.
    assert _validate(_fix_spec(_plan("SRC/App.py", "create"))) == [
        "SRC/App.py: file already exists in the repo"
    ]


def test_validate_spec_applies_the_path_rules() -> None:
    rules = PathRules(paths=("src/**", "tests/**"), allow_manifests=False)
    reasons = _validate(
        _fix_spec(
            _plan(".github/workflows/ci.yml", "create"),
            _plan("pyproject.toml"),
            _plan("docs/readme.md", "create"),
            _plan(".env"),
            _plan("src/../etc/passwd"),
        ),
        rules=rules,
    )
    assert len(reasons) == 5
    assert reasons[0].startswith(".github/workflows/ci.yml: path is CI")
    assert reasons[1].startswith("pyproject.toml: path is a dependency manifest")
    assert reasons[2].startswith("docs/readme.md: path is outside the paths")
    assert reasons[3].startswith(".env: path is on the secret deny list")
    assert reasons[4] == "<change #5>: path is not a clean repo-relative path"


def test_validate_spec_max_files() -> None:
    spec = _fix_spec(*[_plan(f"src/new{i}.py", "create") for i in range(4)])
    assert _validate(spec, max_files=3) == ["spec changes 4 files; the limit is 3"]
    assert _validate(spec, max_files=4) == []


def test_validate_spec_duplicate_path() -> None:
    reasons = _validate(_fix_spec(_plan("src/app.py"), _plan("src/app.py", what="Again")))
    assert reasons == ["src/app.py: listed more than once"]
    # Paths that differ only in case are the same file on a case-insensitive checkout.
    reasons = _validate(_fix_spec(_plan("src/new.py", "create"), _plan("SRC/New.py", "create")))
    assert reasons == ["SRC/New.py: listed more than once"]
    reasons = _validate(_fix_spec(_plan("SRC/New.py", "create"), _plan("src/new.py", "create")))
    assert reasons == ["src/new.py: listed more than once"]


def test_validate_spec_refuses_ticket_text_copied_verbatim() -> None:
    copied = "every webhook delivery to our endpoint fails after the first attempt and nothing"
    reasons = _validate(
        _fix_spec(
            _plan("src/app.py", what=f"Fix it: {copied}"),
            problem=f"Reported: {copied} is retried.",
        )
    )
    assert reasons == [
        "problem copies ticket text verbatim",
        "change #1 what copies ticket text verbatim",
    ]
    assert all(copied not in r for r in reasons)


def test_validate_spec_scrubs_every_text_field() -> None:
    reasons = _validate(
        _fix_spec(
            _plan("src/app.py"),
            title="Retry fix @channel",
            out_of_scope=[f"Ask {ORIGINAL}"],
            risks=["See https://evil.example.net/x"],
        )
    )
    assert len(reasons) == 1
    assert reasons[0].startswith("spec text fails the scrub: ")
    for category in ("leak:EMAIL", "mention", "link"):
        assert category in reasons[0]
    assert "evil.example.net" not in reasons[0] and ORIGINAL not in reasons[0]


def test_validate_spec_never_echoes_a_refused_path() -> None:
    bad = f"notes/{ORIGINAL}.md"
    reasons = _validate(_fix_spec(_plan(bad, "create"), _plan("src/missing.py")))
    assert reasons
    assert all(ORIGINAL not in r and "jane.doe" not in r for r in reasons)
    assert any(r.startswith("<change #1>") for r in reasons)


@pytest.mark.parametrize(
    "path",
    [
        "src/a‮b.py",  # right-to-left override (Cf)
        "src/a​b.py",  # zero-width space (Cf)
        "src/a⁦b.py",  # isolate (Cf)
        "src/a﻿b.py",  # BOM in a name (Cf)
        "src/a b.py",  # line separator (Zl)
        "src/a b.py",  # paragraph separator (Zp)
        "src/a\x07b.py",  # control (Cc)
        "src/a\x85b.py",  # next line (Cc)
        "src/café.py",  # not NFC
    ],
)
def test_path_with_bidi_format_or_control_characters_refused(path: str) -> None:
    assert RULES.refusal(path) is not None


def test_nfc_non_ascii_path_allowed() -> None:
    assert RULES.refusal("src/café.py") is None
