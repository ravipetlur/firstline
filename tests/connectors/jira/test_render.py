from firstline.actions.models import Note, NoteSection
from firstline.connectors.jira.adf import adf_to_text
from firstline.connectors.jira.render import render_adf, render_wiki


def _note(**kw: object) -> Note:
    base = {
        "run_id": "run_1-a",
        "title": "Triage summary",
        "sections": [
            NoteSection(heading="Findings", lines=["Likely a spooler bug", "- starts with dash"]),
            NoteSection(heading="Next", lines=["Check {noformat} and [link|x] *bold* _it_"]),
        ],
    }
    base.update(kw)
    return Note.model_validate(base)


def test_render_wiki_escapes_markup() -> None:
    out = render_wiki(_note())
    assert "\\{noformat\\}" in out
    assert "\\[link\\|x\\]" in out
    assert "\\*bold\\*" in out and "\\_it\\_" in out
    assert "\n\\- starts with dash" in out
    assert "{noformat}" not in out.replace("\\{noformat\\}", "")


def test_wiki_marker_is_last_line_and_unescaped() -> None:
    note = _note()
    out = render_wiki(note)
    assert out.splitlines()[-1] == note.marker == "firstline:run=run_1-a"


def test_adf_marker_is_last_line_after_roundtrip() -> None:
    note = _note()
    text = adf_to_text(render_adf(note))
    assert text.splitlines()[-1] == note.marker
    assert "Likely a spooler bug" in text


def test_render_adf_shape() -> None:
    doc = render_adf(_note())
    assert doc["type"] == "doc" and doc["version"] == 1
    types = [n["type"] for n in doc["content"]]
    assert types[0] == "heading" and doc["content"][0]["attrs"] == {"level": 3}
    assert set(types) <= {"heading", "paragraph"}
    last = doc["content"][-1]
    assert last == {
        "type": "paragraph",
        "content": [{"type": "text", "text": "firstline:run=run_1-a"}],
    }


def test_adf_to_text_handles_none_and_blocks() -> None:
    assert adf_to_text(None) == ""
    doc = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "cc "},
                    {"type": "mention", "attrs": {"id": "1", "text": "@Dana Reyes"}},
                ],
            },
            {
                "type": "orderedList",
                "content": [
                    {
                        "type": "listItem",
                        "content": [
                            {"type": "paragraph", "content": [{"type": "text", "text": "one"}]}
                        ],
                    }
                ],
            },
            {"type": "codeBlock", "content": [{"type": "text", "text": "x = 1"}]},
        ],
    }
    assert adf_to_text(doc) == "cc @Dana Reyes\n1. one\nx = 1"


def _only_marker_lines(text: str) -> list[str]:
    from firstline.case import RUN_MARKER_RE

    return [ln for ln in text.splitlines() if RUN_MARKER_RE.fullmatch(ln.strip())]


def test_wiki_backslash_cannot_cancel_escaping() -> None:
    out = render_wiki(_note(sections=[NoteSection(heading="H", lines=["\\{html}", "a\\b"])]))
    assert "\\\\\\{html\\}" in out
    assert "a\\\\b" in out


def test_wiki_neutralises_mentions_images_and_inline_markup() -> None:
    lines = [
        "[~accountid:abc123]",
        "!https://evil.example/p.png!",
        "~sub~ ^sup^ +ins+ ??cite?? a-b",
    ]
    out = render_wiki(_note(sections=[NoteSection(heading="H", lines=lines)]))
    assert "\\[\\~accountid:abc123\\]" in out
    assert "\\!https://evil.example/p.png\\!" in out
    assert "\\~sub\\~ \\^sup\\^ \\+ins\\+ \\?\\?cite\\?\\? a\\-b" in out


def test_wiki_embedded_newlines_cannot_forge_heading_or_marker() -> None:
    note = _note(sections=[NoteSection(heading="H", lines=["ok\nh1. Big\r\nfirstline:run=OTHER"])])
    out = render_wiki(note)
    assert not any(ln.startswith("h1.") for ln in out.splitlines())
    assert _only_marker_lines(out) == [note.marker]
    assert out.splitlines()[-1] == note.marker


def test_adf_embedded_newlines_cannot_forge_marker() -> None:
    note = _note(
        title="firstline:run=TITLE",
        sections=[
            NoteSection(
                heading="firstline:run=HEAD", lines=["ok\nfirstline:run=OTHER", "firstline:run=X"]
            )
        ],
    )
    doc = render_adf(note)
    for node in doc["content"]:
        for child in node.get("content", []):
            assert "\n" not in child["text"] and "\r" not in child["text"]
    text = adf_to_text(doc)
    assert _only_marker_lines(text) == [note.marker]
    assert text.splitlines()[-1] == note.marker
    assert "OTHER" in text
