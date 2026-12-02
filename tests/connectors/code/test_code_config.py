from pathlib import Path

import pytest

from firstline.config import ConfigError, load_config

MINIMAL = """
context_pack: ./cp
sources:
  - type: jira
    site: https://example-support.atlassian.net
    email: bot@example.com
    token: env:JIRA_TOKEN
    projects: [SUP]
"""


def write(tmp_path: Path, extra: str = "") -> Path:
    p = tmp_path / "c.yaml"
    p.write_text(MINIMAL + extra)
    return p


def test_code_defaults(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path))
    assert cfg.code.mirror_dir is None
    assert cfg.code.fetch_timeout_seconds == 300
    assert cfg.code.search_timeout_seconds == 5.0
    assert cfg.code.credentials == []
    assert cfg.code.mirror_path(Path("/x/fl.db")) == Path("/x/code-mirrors")


def test_code_search_timeout(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "code: {search_timeout_seconds: 12.5}\n"))
    assert cfg.code.search_timeout_seconds == 12.5


def test_code_mirror_dir_override(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "code: {mirror_dir: /m}\n"))
    assert cfg.code.mirror_path(Path("/x/fl.db")) == Path("/m")


def test_code_credentials_parse_and_validate(tmp_path: Path) -> None:
    ok = "code:\n  credentials:\n    - {host: git.example.com, token: 'env:GIT_TOK'}\n"
    cfg = load_config(write(tmp_path, ok))
    assert cfg.code.credentials[0].username == "x-access-token"
    bad = [
        "code:\n  credentials:\n    - {host: 'https://x', token: 'env:T'}\n",
        "code:\n  credentials:\n    - {host: a.example, token: 'env:T'}\n"
        "    - {host: a.example, token: 'env:U'}\n",
        "code:\n  credentials:\n    - {host: a.example, token: plain}\n",
        "code:\n  credentials:\n    - {host: a.example, token: 'env:T', username: 'a b'}\n",
        "code: {fetch_timeout_seconds: 5}\n",
        "code: {search_timeout_seconds: 0}\n",
        "code: {search_timeout_seconds: 61}\n",
    ]
    for extra in bad:
        with pytest.raises(ConfigError):
            load_config(write(tmp_path, extra))
