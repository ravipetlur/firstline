"""The admin UI's import boundaries: it reads the store, and only it touches the web stack."""

from __future__ import annotations

import configparser
import re
import subprocess
import sys
from pathlib import Path

import pytest
from importlinter.cli import lint_imports

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".importlinter"

UI_FORBIDDEN = {
    "firstline.connectors",
    "firstline.llm",
    "firstline.actions.writeback",
    "firstline.app",
    "firstline.engine",
    "firstline.lanes",
    "firstline.replay",
    "firstline.tools",
    "firstline.cli",
    "firstline.agents",
    "claude_agent_sdk",
}


def _lines(value: str) -> set[str]:
    return {line.strip() for line in value.splitlines() if line.strip()}


def test_ui_contracts_present(capsys: pytest.CaptureFixture[str]) -> None:
    parser = configparser.ConfigParser()
    parser.read(CONFIG, encoding="utf-8")
    ui = parser["importlinter:contract:ui-boundary"]
    assert ui["type"] == "forbidden"
    assert _lines(ui["source_modules"]) == {"firstline.ui"}
    assert _lines(ui["forbidden_modules"]) == UI_FORBIDDEN
    web = parser["importlinter:contract:web-framework"]
    assert web["type"] == "forbidden"
    assert _lines(web["source_modules"]) == {"firstline"}
    assert _lines(web["forbidden_modules"]) == {"starlette", "jinja2", "uvicorn"}
    assert _lines(web["ignore_imports"]) == {
        "firstline.ui.** -> starlette",
        "firstline.ui.** -> jinja2",
        "firstline.ui.** -> uvicorn",
    }

    status = lint_imports(config_filename=str(CONFIG), no_cache=True, no_logo=True)
    out = capsys.readouterr().out
    assert status == 0, out
    # No total: parallel work adds contracts to the shared file. Every contract is kept and
    # these two are among them (import-linter wraps long names, so whitespace is folded).
    assert re.search(r"Contracts: \d+ kept, 0 broken\.", out), out
    flat = " ".join(out.split())
    assert f"{ui['name']} KEPT" in flat
    assert f"{web['name']} KEPT" in flat


def test_stdlib_modules_import_without_the_web_framework() -> None:
    """`firstline ui` must validate its arguments and explain a missing extra without it."""
    code = (
        "import sys\n"
        "for name in ('starlette', 'jinja2', 'uvicorn', 'markupsafe'):\n"
        "    sys.modules[name] = None\n"
        "import firstline.ui, firstline.ui.net, firstline.ui.db, firstline.ui.queries.status\n"
        "from firstline.ui.net import REVIEWER_RE, is_loopback, sanitize_reviewer\n"
        "assert is_loopback('127.0.0.1') and sanitize_reviewer('a b') == 'ab'\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
