"""Synthetic `web-app` repo shared by the CodeReader contract (fake and git backends).

All secret-looking values are fakes; PEM markers are built at runtime so no private-key
literal appears in source. `SYMLINKS` belong to the first commit.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from firstline.connectors.code.catalog import RepoSpec
from firstline.connectors.code.fake import FakeRepo
from firstline.connectors.code.guarded import CodeLimits, RawCommit

REPO = "web-app"
DESCRIPTION = "Synthetic web app used by the code reader tests."
TEST_LIMITS = CodeLimits(max_file_bytes=4096, search_timeout_s=1.0, max_read_lines=50)
CATALOG_EXCLUDE = ("vendor/**",)
SYMLINKS = {"src/link_to_env": "../.env"}

PEM_BEGIN = "-----BEGIN " + "RSA PRIVATE KEY-----"
PEM_END = "-----END " + "RSA PRIVATE KEY-----"

# Values that must never leave the reader.
PLANTED_SECRETS = (
    "AKIAFAKEFAKEFAKE0000",
    "ghp_FAKEFAKEFAKEFAKEFAKE0000",
    "FAKEFAKEFAKE0000",
    "FAKEFAKEFAKE0001",
    "MIIFAKE",
    "ops@example.com",
)

README = b"# Web app\nSynthetic fixture repo.\n"

INVOICE_V1 = b'''"""Invoices."""


class InvoiceError(Exception):
    pass


def total_cents(lines):
    currency = lines[0].currency
    for line in lines:
        if line.currency != currency:
            raise InvoiceError("currency mismatch")
    return sum(line.cents for line in lines)
'''

INVOICE_V2 = INVOICE_V1.replace(
    b"return sum(line.cents for line in lines)",
    b"return round(sum(line.cents for line in lines))",
)

HANDLERS_V1 = b"""import logging

log = logging.getLogger(__name__)


def export(job):
    try:
        job.run()
    except OSError as err:
        log.error("export failed: %s", err)
        raise
"""

HANDLERS_V3 = b"""import logging

log = logging.getLogger(__name__)


def export(job, attempts=3):
    for attempt in range(attempts):
        try:
            return job.run()
        except OSError as err:
            log.error("export failed: %s", err)
            if attempt == attempts - 1:
                raise
"""

SETTINGS = "\n".join(
    [
        "DEBUG = False",
        'AWS_ACCESS_KEY_ID = "AKIAFAKEFAKEFAKE0000"',
        'GITHUB_TOKEN = "ghp_FAKEFAKEFAKEFAKEFAKE0000"',
        'DB_PASSWORD = "FAKEFAKEFAKE0000"',
        'TLS_KEY = """',
        PEM_BEGIN,
        "MIIFAKE",
        PEM_END,
        '"""',
        'ADMIN = "ops@example.com"',
        "# legacy keys: AKIAFAKEFAKEFAKE0000 ghp_FAKEFAKEFAKEFAKEFAKE0000",
        "",
    ]
).encode()

LONG = "".join(f"x_{n} = {n}\n" for n in range(1, 81)).encode()

# Line 3 glues the key to a literal backslash-n (no detector sees it there); only line 44
# holds a detectable copy, 41 lines further down.
MESSAGES = "\n".join(
    ['"""User-facing messages."""', "", 'MSG = "x\\nAKIAFAKEFAKEFAKE0000"']
    + [f'HINT_{i} = "hint {i}"' for i in range(1, 41)]
    + ["# AKIAFAKEFAKEFAKE0000", ""]
).encode()

# One 4090-character line with `needle` at offset 2000 (under the 4096-byte test cap).
MINIFIED = ("v" * 2000 + "needle" + "v" * 2084 + "\n").encode()

# Pre-scrubbed values with other copies the pre-scrub patterns alone would miss: a
# connection URL (no credential key) and a comment next to the assignment.
COMPOSE = b"""services:
  db:
    environment:
      POSTGRES_PASSWORD: FAKEFAKEFAKE0000
  app:
    environment:
      DATABASE_URL: postgres://app:FAKEFAKEFAKE0000@db:5432/app
"""

DB_SETTINGS = b'''"""Database settings."""

DB_PASSWORD = "FAKEFAKEFAKE0001"
# hint FAKEFAKEFAKE0001
'''

COMMITS: list[tuple[str, str, dict[str, bytes | None]]] = [
    (
        "2026-11-01T10:00:00+00:00",
        "Initial import",
        {
            "README.md": README,
            "src/billing/__init__.py": b'"""Billing."""\n',
            "src/billing/invoice.py": INVOICE_V1,
            "src/api/handlers.py": HANDLERS_V1,
            "config/settings.py": SETTINGS,
            "src/long.py": LONG,
            ".env": b"FLAG=dotenvonly\n",
            "deploy/server.pem": b"pemonly\n",
            "secrets/api.txt": b"secretdironly\n",
            "keys/id_rsa": b"keyonly\n",
            "config/credentials.json": b'{"x": "credjsononly"}\n',
            "vendor/lib.js": b"vendoronly\n",
            "assets/logo.png": b"\x89PNG\0\0pngonly",
            "big/data.txt": b"bigonly " * 625,
            "src/fixtures/aaa.txt": ("a" * 3000 + "b").encode(),
            "src/web/app.min.js": MINIFIED,
            "docs/crlf.txt": b"one\r\ntwo needle\r\n",
            "src/messages.py": MESSAGES,
            "ops/docker-compose.yml": COMPOSE,
            "app/db.py": DB_SETTINGS,
        },
    ),
    (
        "2026-11-10T09:00:00+00:00",
        "Fix currency rounding (reported by ops@example.com)",
        {"src/billing/invoice.py": INVOICE_V2},
    ),
    (
        "2026-11-20T15:30:00+00:00",
        "Add retry to export handler",
        {"src/api/handlers.py": HANDLERS_V3, "secrets/api.txt": b"secretdironly v2\n"},
    ),
]


def spec(url: str) -> RepoSpec:
    return RepoSpec(
        name=REPO,
        url=url,
        default_branch="main",
        description=DESCRIPTION,
        include=("**",),
        exclude=CATALOG_EXCLUDE,
    )


def final_files() -> dict[str, bytes]:
    """Regular files at the last commit (symlinks not included)."""
    files: dict[str, bytes] = {}
    for _, _, changes in COMMITS:
        for path, data in changes.items():
            if data is None:
                files.pop(path, None)
            else:
                files[path] = data
    return files


def commit_dates() -> list[datetime]:
    """Commit dates, newest first (the order `recent_changes` returns)."""
    return [datetime.fromisoformat(date) for date, _, _ in reversed(COMMITS)]


GIT_FIXTURE_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.com",
    "GIT_COMMITTER_NAME": "fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.com",
}


def fixture_git(
    cwd: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    stdin: bytes | None = None,
) -> str:
    """Run git on a test fixture repo (no user or system config, fixed identity).

    Inherited `GIT_*` variables (`GIT_DIR`, `GIT_INDEX_FILE`, ...) are dropped first.
    """
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    out = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**inherited, **GIT_FIXTURE_ENV, **(env or {})},
        input=stdin,
        check=True,
        capture_output=True,
    )
    return out.stdout.decode().strip()


def build_git_repo(dest: Path) -> Path:
    """`COMMITS` (plus `SYMLINKS` in the first) as a git repo at `dest`, branch `main`.

    Author and committer dates come from `COMMITS`.
    """
    dest.mkdir(parents=True)
    fixture_git(dest, "init", "-q", "-b", "main")
    for i, (date, subject, changes) in enumerate(COMMITS, start=1):
        for path, data in changes.items():
            if data is None:
                fixture_git(dest, "rm", "-q", "--", path)
                continue
            (dest / path).parent.mkdir(parents=True, exist_ok=True)
            (dest / path).write_bytes(data)
        if i == 1:
            for link, target in SYMLINKS.items():
                (dest / link).parent.mkdir(parents=True, exist_ok=True)
                os.symlink(target, dest / link)
        fixture_git(dest, "add", "-A")
        dates = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        fixture_git(dest, "commit", "-q", "-m", subject, env=dates)
    return dest


def fake_repo() -> FakeRepo:
    commits: list[RawCommit] = []
    for i, (date, subject, changes) in enumerate(COMMITS, start=1):
        files = set(changes) | (set(SYMLINKS) if i == 1 else set[str]())
        commits.append(
            RawCommit(
                sha=f"{i:040x}",
                date=datetime.fromisoformat(date),
                subject=subject,
                files=tuple(sorted(files)),
            )
        )
    commits.reverse()
    return FakeRepo(
        spec=spec(f"file:///fake/{REPO}.git"),
        files=dict(final_files()),
        symlinks=dict(SYMLINKS),
        commits=commits,
    )
