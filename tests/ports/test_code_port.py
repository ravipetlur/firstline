from __future__ import annotations

import pytest
from pydantic import ValidationError

from firstline.ports.code import (
    CodeHit,
    CodeReaderError,
    CommitInfo,
    InvalidRequestError,
    PathNotAllowedError,
    PathNotFoundError,
    QueryTimeoutError,
    RepoUnavailableError,
    UnknownRepoError,
)


def test_models_are_frozen_and_reject_extra() -> None:
    hit = CodeHit(path="a.py", line=1, snippet="x")
    with pytest.raises(ValidationError):
        hit.line = 2  # type: ignore[misc]
    with pytest.raises(ValidationError):
        CodeHit(path="a.py", line=1, snippet="x", author="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        CodeHit(path="a.py", line=0, snippet="x")


def test_commit_info_has_no_author_fields() -> None:
    assert set(CommitInfo.model_fields) == {"sha", "date", "subject", "files", "files_total"}


@pytest.mark.parametrize(
    "error",
    [
        UnknownRepoError,
        InvalidRequestError,
        PathNotAllowedError,
        PathNotFoundError,
        QueryTimeoutError,
        RepoUnavailableError,
    ],
)
def test_errors_share_base(error: type[Exception]) -> None:
    assert issubclass(error, CodeReaderError)
