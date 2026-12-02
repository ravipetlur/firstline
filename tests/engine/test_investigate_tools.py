"""InvestigateTools: the KB and similar-ticket tools, and the lane's repo entries.

The logs and code-reader tools are covered in test_investigate_ports.py; what used to be the
local exporter's job (deny-list, symlinks, redaction, line preservation) is the code reader's,
covered by its contract tests and by the snapshot test there.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from firstline.case import Case
from firstline.clock import utcnow
from firstline.engine.investigate_tools import tools_factory
from firstline.lanes.investigate import RepoEntry
from firstline.safety.redact import Redactor
from firstline.tools.kb import MarkdownKB
from firstline.tools.similar import SimilarIndex


def _case(key: str, title: str) -> Case:
    return Case(source="fake", key=key, title=title, body="b", status="open", updated=utcnow())


def test_kb_and_similar_tickets(tmp_path: Path) -> None:
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "webhooks.md").write_text("# Webhook retries\n\nWebhooks retry with backoff.\n")
    cur = _case("SUP-1", "webhook retry failing")
    index = SimilarIndex.build(
        [_case("SUP-2", "webhook retry failing again"), _case("SUP-3", "billing invoice")],
        redaction_secret=b"k",
    )
    factory = tools_factory(kb=MarkdownKB(kb), index=index, code=None, logs=None, logs_cfg=None)
    tools = factory(cur, Redactor("SUP-1", b"k"))
    assert "webhooks.md" in tools.kb_search("webhook retry")
    assert tools.kb_search("zzzz") == "No matching articles."
    assert "SUP-2" in tools.similar_tickets()


def test_similar_tickets_without_index(tmp_path: Path) -> None:
    factory = tools_factory(
        kb=MarkdownKB(tmp_path), index=None, code=None, logs=None, logs_cfg=None
    )
    tools = factory(_case("SUP-1", "t"), Redactor("SUP-1", b"k"))
    assert tools.similar_tickets() == "no similar tickets"


@pytest.mark.parametrize("name", ["../x", "/abs", "a/b", "..", ".hidden", "a..b/c", ""])
def test_repo_entry_rejects_path_like_names(name: str) -> None:
    with pytest.raises(ValueError):
        RepoEntry(name=name)


def test_repo_entry_accepts_plain_names() -> None:
    assert RepoEntry(name="acme-api_v2.1").name == "acme-api_v2.1"


def test_repo_entry_has_no_url_or_globs() -> None:
    """The code catalog owns urls and include/exclude; the lane only selects repos."""
    for extra in ({"url": "https://git.example.com/a.git"}, {"include": ["**"]}):
        with pytest.raises(ValidationError):
            RepoEntry.model_validate({"name": "a", **extra})
