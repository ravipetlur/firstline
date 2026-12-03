from __future__ import annotations

import pytest
from pydantic import ValidationError

from firstline.ports.codehost import (
    Change,
    FileChange,
    Hunk,
    NotSentError,
    PullRequestDraft,
)

SHA = "a" * 40


def _change(*files: FileChange) -> Change:
    return Change(repo="acme", base_commit=SHA, files=list(files))


def test_hunk_start_is_one_based() -> None:
    with pytest.raises(ValidationError):
        Hunk(start=0, old=[], new=["x"])


def test_base_commit_must_be_lowercase_hex() -> None:
    with pytest.raises(ValidationError):
        Change(repo="acme", base_commit="A" * 40, files=[])
    with pytest.raises(ValidationError):
        Change(repo="acme", base_commit="abc", files=[])


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        Hunk.model_validate({"start": 1, "old": [], "new": [], "oops": 1})


def test_changed_lines_counts_added_and_removed() -> None:
    change = _change(
        FileChange(path="a.py", action="modify", hunks=[Hunk(start=2, old=["x", "y"], new=["z"])]),
        FileChange(path="b.py", action="create", hunks=[Hunk(start=1, old=[], new=["1", "2"])]),
    )
    assert change.changed_lines() == 5


def test_unified_without_base_has_no_context() -> None:
    change = _change(
        FileChange(path="a.py", action="modify", hunks=[Hunk(start=2, old=["x"], new=["y"])]),
        FileChange(path="n.py", action="create", hunks=[Hunk(start=1, old=[], new=["1"])]),
    )
    out = change.unified()
    assert "--- a/a.py" in out and "+++ b/a.py" in out
    assert "@@ -2,1 +2,1 @@" in out
    assert "-x\n+y" in out
    assert "--- /dev/null" in out and "+++ b/n.py" in out
    assert " " not in [ln[:1] for ln in out.splitlines() if ln and ln[0] == " "]


def test_unified_with_base_has_three_lines_of_context() -> None:
    base = {"a.py": [f"l{i}" for i in range(1, 11)]}
    change = _change(
        FileChange(path="a.py", action="modify", hunks=[Hunk(start=5, old=["l5"], new=["L5"])])
    )
    out = change.unified(base)
    lines = out.splitlines()
    assert " l2" in lines and " l8" in lines
    assert " l1" not in lines and " l9" not in lines
    assert "-l5" in lines and "+L5" in lines


def test_not_sent_error_retryable_flag() -> None:
    assert NotSentError("no").retryable is False
    assert NotSentError("later", retryable=True).retryable is True


def test_draft_title_max_72() -> None:
    kwargs = {
        "repo": "acme",
        "upstream": "acme/app",
        "fork": "firstline-bot/app",
        "base_branch": "main",
        "branch": "firstline/sup-5-01234567",
        "body": "b",
        "change": _change(),
        "marker": "m",
    }
    PullRequestDraft(title="t" * 72, **kwargs)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        PullRequestDraft(title="t" * 73, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "sep", ["\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " "]
)
def test_hunk_items_reject_line_separators(sep: str) -> None:
    with pytest.raises(ValidationError):
        Hunk(start=1, old=[f"a{sep}b"], new=[])
    with pytest.raises(ValidationError):
        Hunk(start=1, old=[], new=[f"a{sep}b"])
