from __future__ import annotations

import time

import pytest

from firstline.connectors.code import text as text_mod
from firstline.connectors.code.text import (
    MARK_CREDENTIAL,
    MARK_PRIVATE_KEY,
    decode,
    is_binary,
    line_of,
    line_starts,
    prescrub,
    snippet_window,
    split_lines,
)
from firstline.safety.redact import RedactionError

BEGIN = "-----BEGIN " + "RSA PRIVATE KEY-----"
END = "-----END " + "RSA PRIVATE KEY-----"


def test_prescrub_pem_block_line_preserving() -> None:
    text = "a\n" + BEGIN + "\nMIIFAKE\nFAKE==\n" + END + "\nb\n"
    out = prescrub(text, "k.py")
    assert out.count("\n") == text.count("\n")
    assert "MIIFAKE" not in out
    assert "PRIVATE KEY-----" not in out
    assert MARK_PRIVATE_KEY in out
    lines = out.split("\n")
    assert lines[0] == "a"
    assert lines[-2] == "b"


def test_prescrub_unterminated_pem_runs_to_end() -> None:
    text = "a\n" + BEGIN + "\nMIIFAKE\nmore\nlast"
    out = prescrub(text, "k.py")
    assert out.count("\n") == text.count("\n")
    assert "MIIFAKE" not in out
    assert "more" not in out
    assert "last" not in out
    assert out.startswith("a\n")


def test_prescrub_inline_pem_in_string() -> None:
    text = 'KEY = "' + BEGIN + "\\nMIIFAKE\\n" + END + '"\nnext = 1\n'
    out = prescrub(text, "k.py")
    assert out.count("\n") == text.count("\n")
    assert "MIIFAKE" not in out
    assert "next = 1" in out


@pytest.mark.parametrize(
    "line",
    [
        'DB_PASSWORD = "FAKEFAKEFAKE0000"',
        "\"api_key\": 'FAKEFAKEFAKE0000'",
        'client_secret := "FAKEFAKEFAKE0000"',
        ':auth_token => "FAKEFAKEFAKE0000"',
    ],
)
def test_prescrub_credential_literals(line: str) -> None:
    out = prescrub(line, "x.py")
    assert "FAKEFAKEFAKE0000" not in out
    assert MARK_CREDENTIAL in out


@pytest.mark.parametrize(
    "line",
    ["token = get_token()", 'password = request.form["password"]', 'x = "short"'],
)
def test_prescrub_leaves_code_alone(line: str) -> None:
    assert prescrub(line, "x.py") == line


def test_prescrub_unquoted_only_in_config_files() -> None:
    props = "db.password=FAKEFAKEFAKE0000"
    assert "FAKEFAKEFAKE0000" not in prescrub(props, "app.properties")
    assert "FAKEFAKEFAKE0000" not in prescrub("password: FAKEFAKEFAKE0000", "config.yaml")
    assert prescrub(props, "notes.py") == props


def test_prescrub_long_identifier_is_linear() -> None:
    start = time.monotonic()
    prescrub("a" * 100_000 + " = 1", "x.py")
    assert time.monotonic() - start < 1.0


def test_split_lines_crlf() -> None:
    assert split_lines("a\r\nb\r\n") == ["a", "b"]
    assert split_lines("a\nb") == ["a", "b"]
    assert split_lines("") == []
    assert split_lines("\n") == [""]


def test_line_of_matches_split_lines() -> None:
    text = "x\ny\r\nz"
    starts = line_starts(text)
    assert line_of(starts, text.index("x")) == 1
    assert line_of(starts, text.index("y")) == 2
    assert line_of(starts, text.index("z")) == 3


@pytest.mark.parametrize("text", ["x\ny\r\nz", "a\n\nb\n", "a\n", "\n", "", "a\r\n\r\nb"])
def test_line_starts_agrees_with_split_lines(text: str) -> None:
    starts = line_starts(text)
    assert len(starts) == len(split_lines(text))


def test_line_of_blank_and_trailing_newline() -> None:
    text = "a\n\nb\n"
    starts = line_starts(text)
    assert line_of(starts, text.index("b")) == 3
    assert line_of(starts, 2) == 2  # the blank line


def test_is_binary_and_decode() -> None:
    assert is_binary(b"PNG\0abc")
    assert not is_binary(b"plain text")
    assert decode(b"caf\xe9") == "caf�"
    assert decode(b"\xef\xbb\xbfhi") == "hi"


def test_snippet_window() -> None:
    line = "".join(chr(97 + i % 26) for i in range(1000))
    out = snippet_window(line, 500, 240)
    assert out == line[500 - 60 : 500 - 60 + 240].strip()
    assert line[500] in out
    assert snippet_window("  short  ", 2, 240) == "short"


def _pem(label: str, *, eol: str = "\n") -> str:
    begin = "-----BEGIN " + label + "PRIVATE KEY-----"
    end = "-----END " + label + "PRIVATE KEY-----"
    return eol.join(["pre", begin, "MIIFAKEBODY", "MOREFAKE", end, "post", ""])


@pytest.mark.parametrize("label", ["", "RSA ", "ENCRYPTED ", "OPENSSH ", "EC "])
def test_prescrub_pem_variants(label: str) -> None:
    text = _pem(label)
    out = prescrub(text, "k.txt")
    assert out.count("\n") == text.count("\n")
    assert "MIIFAKEBODY" not in out
    assert "MOREFAKE" not in out
    assert "post" in out


def test_prescrub_pem_crlf_and_two_blocks() -> None:
    text = _pem("RSA ", eol="\r\n") + _pem("EC ")
    out = prescrub(text, "k.txt")
    assert out.count("\n") == text.count("\n")
    assert "MIIFAKEBODY" not in out
    assert out.count("post") == 2


def test_prescrub_quoted_passphrase_and_long_value() -> None:
    out = prescrub('password = "correct horse battery staple"', "x.py")
    assert "horse" not in out
    assert MARK_CREDENTIAL in out
    long_value = "Z" * 600
    out = prescrub(f"api_key = '{long_value}'", "x.py")
    assert "ZZZZ" not in out
    assert MARK_CREDENTIAL in out


@pytest.mark.parametrize(
    ("line", "path"),
    [
        ("password: abc#defgh123", "c.yaml"),
        ("password: abcdefgh;ijk123", "c.ini"),
        ("password: FAKEFAKE0000 # note", "c.yml"),
        ("ENV API_TOKEN=FAKEFAKEFAKE0000", "Dockerfile"),
        ("ENV API_TOKEN=FAKEFAKEFAKE0000", "build/Dockerfile.prod"),
        ("export DB_PASSWORD=FAKEFAKEFAKE0000", "deploy.sh"),
        ("DB_PASSWORD=FAKEFAKEFAKE0000", ".env"),
        ("DB_PASSWORD=FAKEFAKEFAKE0000", ".env.local"),
    ],
)
def test_prescrub_unquoted_config_forms(line: str, path: str) -> None:
    out = prescrub(line, path)
    assert "FAKE" not in out
    assert "defgh123" not in out
    assert "ijk123" not in out
    assert MARK_CREDENTIAL in out


def test_prescrub_unquoted_not_applied_to_code_files() -> None:
    line = "password: FAKEFAKEFAKE0000"
    assert prescrub(line, "notes.py") == line


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ("auth" * 50_000 + " = 1", "x.js"),
        ("secret." * 30_000, "x.js"),
        ("a.auth" * 40_000, "c.yaml"),
        ("auth" * 50_000 + ": 1", "c.yaml"),
        ("x" * 100_000 + "auth", "x.js"),
        ("x" * 100_000 + "auth", "c.yaml"),
        ("a=" * 50_000, "d.sh"),
        ("a" * 100_000 + " = 1", "x.py"),
    ],
)
def test_prescrub_keyword_dense_runs_are_linear(text: str, path: str) -> None:
    start = time.monotonic()
    prescrub(text, path)
    assert time.monotonic() - start < 1.0


def test_prescrub_timeout_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(text_mod, "SCRUB_TIMEOUT_S", 1e-9)
    text = 'password = "abcdefghij"\n' * 50_000
    with pytest.raises(RedactionError):
        prescrub(text, "x.py")


@pytest.mark.parametrize(
    ("text", "path"),
    [
        # docker-compose: the password again inside a connection URL
        (
            "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: FAKEFAKEFAKE0000\n"
            "  app:\n    environment:\n"
            "      DATABASE_URL: postgres://app:FAKEFAKEFAKE0000@db:5432/app\n",
            "docker-compose.yml",
        ),
        # a comment next to the assignment
        ('DB_PASSWORD = "FAKEFAKEFAKE0000"\n# hint FAKEFAKEFAKE0000\n', "app/db.py"),
        # a second copy on the same line
        ("connect(password='FAKEFAKEFAKE0000')  # hint FAKEFAKEFAKE0000\n", "app/db.py"),
        # the first token of an unquoted value, used elsewhere
        ("password: FAKEFAKEFAKE0000 # note\nurl: x://u:FAKEFAKEFAKE0000@h\n", "c.yml"),
    ],
)
def test_prescrub_sweeps_every_copy_of_a_value(text: str, path: str) -> None:
    out = prescrub(text, path)
    assert "FAKEFAKEFAKE0000" not in out
    assert out.count("\n") == text.count("\n")
    assert out.count(MARK_CREDENTIAL) == text.count("FAKEFAKEFAKE0000")


def test_prescrub_sweep_keeps_the_text_around_a_copy() -> None:
    text = "POSTGRES_PASSWORD: FAKEFAKEFAKE0000\nDATABASE_URL: postgres://app:FAKEFAKEFAKE0000@db/app\n"
    assert prescrub(text, "compose.yaml").split("\n")[1] == (
        f"DATABASE_URL: postgres://app:{MARK_CREDENTIAL}@db/app"
    )


def test_prescrub_sweep_covers_overlapping_values() -> None:
    # FAKEFAKEFAKE0000 lies inside the longer key; every copy of either goes whole.
    text = (
        'AWS_ACCESS_KEY = "AKIAFAKEFAKEFAKE0000"\nDB_PASSWORD = "FAKEFAKEFAKE0000"\n'
        "# old: AKIAFAKEFAKEFAKE0000 FAKEFAKEFAKE0000 xAKIAFAKEFAKEFAKE0000\n"
    )
    out = prescrub(text, "x.py")
    assert out.split("\n")[2] == f"# old: {MARK_CREDENTIAL} {MARK_CREDENTIAL} x{MARK_CREDENTIAL}"


def test_prescrub_sweep_leaves_markers_and_short_values_alone() -> None:
    # A value that occurs inside the markers must not rewrite them; a first token under
    # 8 characters is not swept.
    text = (
        'api_key = "REDACTED"\ntoken = "FAKEFAKEFAKE0000"\nnote = "REDACTED here"\n'
        "password: abcdefg hijklmn\nshort abcdefg stays\n"
    )
    out = prescrub(text, "c.yaml")
    assert out.split("\n") == [
        f'api_key = "{MARK_CREDENTIAL}"',
        f'token = "{MARK_CREDENTIAL}"',
        f'note = "{MARK_CREDENTIAL} here"',
        f"password: {MARK_CREDENTIAL}",
        "short abcdefg stays",
        "",
    ]


def test_prescrub_sweep_fails_closed_on_too_many_values() -> None:
    many = "".join(f'password_{i} = "FAKEVALUE{i:05d}"\n' for i in range(501))
    with pytest.raises(RedactionError):
        prescrub(many, "x.py")
    out = prescrub(many.split("\n", 1)[1], "x.py")  # 500 values are fine
    assert "FAKEVALUE" not in out


def test_prescrub_sweep_respects_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter(range(10_000))

    class Clock:
        @staticmethod
        def monotonic() -> float:
            return next(ticks) * 0.01  # every reading is 10 ms later

    monkeypatch.setattr(text_mod, "time", Clock)
    text = "".join(f'password_{i} = "FAKEVALUE{i:05d}"\n' for i in range(300))
    with pytest.raises(RedactionError):
        prescrub(text, "x.py", timeout_s=1.0)


@pytest.mark.parametrize(
    "line",
    [
        'os.environ["DB_PASSWORD"] = "FAKEFAKEFAKE0000"',
        "cfg['api_key'] = 'FAKEFAKEFAKE0000'",
        'settings[auth_token] = "FAKEFAKEFAKE0000"',
        'ENV["GITHUB_TOKEN"] := "FAKEFAKEFAKE0000"',
    ],
)
def test_prescrub_bracket_assignments(line: str) -> None:
    out = prescrub(line, "x.py")
    assert "FAKEFAKEFAKE0000" not in out
    assert MARK_CREDENTIAL in out


def test_prescrub_bracket_assignment_in_config_file() -> None:
    out = prescrub("secrets[db_password]=FAKEFAKEFAKE0000\n", "deploy.sh")
    assert out == f"secrets[db_password]={MARK_CREDENTIAL}\n"


@pytest.mark.parametrize(
    ("line", "path"),
    [
        ("FOO=bar1234567 PASSWORD=abcdefgh1", "d.sh"),
        ("{user: bob12345, password: secret12345}", "c.yaml"),
        ("name: bobbobbob password: secret12345", "c.yaml"),
        ("a=1 b=2 token=FAKEFAKEFAKE0000", ".env"),
        ('user = "bob bob bob" ; password = "FAKEFAKEFAKE0000"', "x.py"),
    ],
)
def test_prescrub_later_secret_on_same_line(line: str, path: str) -> None:
    out = prescrub(line, path)
    for leaked in ("abcdefgh1", "secret12345", "FAKEFAKEFAKE0000"):
        assert leaked not in out
    assert MARK_CREDENTIAL in out


def test_prescrub_sweep_strips_leading_whitespace_of_a_value() -> None:
    text = 'DB_PASSWORD = "  spacedvalue1  "\nnote: spacedvalue1\n'
    out = prescrub(text, "app/db.py")
    assert "spacedvalue1" not in out
    assert out.split("\n")[1] == f"note: {MARK_CREDENTIAL}"
