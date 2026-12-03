"""Fixtures shared by every admin UI test.

`replay_db` is built once per session from the synthetic fixtures; `db` hands each test its
own copy. Clients use base_url http://127.0.0.1 because local mode rejects any other Host.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from firstline.app import resolve_paths
from firstline.autonomy import ActionKind
from firstline.clock import utcnow
from firstline.config import FirstlineConfig, SecretRef, load_config
from firstline.replay import run_replay
from firstline.store.db import iso
from firstline.store.reviews import ReviewStore
from firstline.ui.db import connect, ensure_schema
from firstline.ui.server import create_app

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "evals" / "fixtures" / "tickets"
SCRIPT = ROOT / "evals" / "fixtures" / "fake_responses.yaml"
EXAMPLE = ROOT / "firstline.example.yaml"
TEST_SECRET = b"ui-test-session-secret-0123456789"

MakeClient = Callable[..., TestClient]


def example_config() -> FirstlineConfig:
    return resolve_paths(load_config(EXAMPLE), EXAMPLE.parent)


@pytest.fixture(scope="session")
def replay_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The replay database, built once.

    Routing rules give each regex search 50 ms and treat a timeout as "no match"; on a busy
    test machine that changes verdicts and proposals from run to run. The fixture raises the
    limit so the same fixtures always give the same database.
    """
    path = tmp_path_factory.mktemp("replay") / "replay.db"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("firstline.lanes.rules.MATCH_TIMEOUT_S", 5.0)
        run_replay(example_config(), FIXTURES, SCRIPT, db_path=path, redaction_secret=b"ui-test")
    return path


@pytest.fixture
def db(tmp_path: Path, replay_db: Path) -> Path:
    """A private copy of the replay database (sqlite backup, so WAL content is included)."""
    path = tmp_path / "ui.db"
    src = sqlite3.connect(str(replay_db))
    dst = sqlite3.connect(str(path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    ensure_schema(path)
    return path


@pytest.fixture
def empty_db(tmp_path: Path) -> Path:
    path = tmp_path / "empty.db"
    ensure_schema(path)
    return path


@pytest.fixture
def cfg() -> FirstlineConfig:
    return example_config()


@pytest.fixture
def make_client(cfg: FirstlineConfig) -> Iterator[MakeClient]:
    """`make_client(db_path, *, token=None, cfg=None, clock=None, users=None) -> TestClient`."""
    clients: list[TestClient] = []
    default_cfg = cfg

    def make(
        db_path: Path,
        *,
        token: str | None = None,
        cfg: FirstlineConfig | None = None,
        clock: Callable[[], datetime] | None = None,
        users: Mapping[str, str] | None = None,
    ) -> TestClient:
        app = create_app(
            cfg or default_cfg,
            db_path=db_path,
            default_reviewer="sam",
            token=token,
            clock=clock or utcnow,
            secret=TEST_SECRET,
            users=users,
        )
        client = TestClient(app, base_url="http://127.0.0.1")
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.close()


@pytest.fixture
def csrf() -> Callable[[TestClient], str]:
    """`csrf(client) -> str`: load /inbox so the client holds the fl_csrf cookie; return it."""

    def get(client: TestClient) -> str:
        client.get("/inbox")
        token = client.cookies.get("fl_csrf")
        assert token, "no fl_csrf cookie after GET /inbox"
        return token

    return get


@pytest.fixture
def add_reviews() -> Callable[..., list[int]]:
    """`add_reviews(db_path, kind, useful, wrong, reviewer="sam") -> outbox ids`.

    Inserts synthetic shadowed proposals (source `fake`, keys `HIST-<n>`) and labels each
    one once: `useful` of them useful, then `wrong` of them wrong.
    """

    def add(
        db_path: Path, kind: ActionKind, useful: int, wrong: int, reviewer: str = "sam"
    ) -> list[int]:
        conn = connect(db_path)
        try:
            start = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM outbox WHERE source='fake' AND key LIKE 'HIST-%'"
                ).fetchone()["n"]
            )
            store = ReviewStore(conn)
            ids: list[int] = []
            labels = ["useful"] * useful + ["wrong"] * wrong
            for i, label in enumerate(labels, start=start + 1):
                now = iso(utcnow())
                cur = conn.execute(
                    "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
                    " created_at, updated_at) VALUES (?, ?, 'fake', ?, 'shadow', 'shadowed',"
                    " '{}', ?, ?)",
                    (f"hist-run-{i}", kind.value, f"HIST-{i}", now, now),
                )
                assert cur.lastrowid is not None
                store.add(cur.lastrowid, label, reviewer=reviewer, actor=f"ui:{reviewer}")
                ids.append(cur.lastrowid)
            return ids
        finally:
            conn.close()

    return add


def approver_config(cfg: FirstlineConfig, *approvers: str) -> FirstlineConfig:
    """`cfg` with `lanes.fix.approvers` set (and a `ui.users` entry for each)."""
    fix = cfg.lanes.fix.model_copy(update={"approvers": list(approvers)})
    users = {
        name: cfg.ui.users.get(name, SecretRef(f"env:UI_{name.upper()}")) for name in approvers
    }
    return cfg.model_copy(
        update={
            "lanes": cfg.lanes.model_copy(update={"fix": fix}),
            "ui": cfg.ui.model_copy(update={"users": users}),
        }
    )


@pytest.fixture
def add_draft_pr() -> Callable[[Path], int]:
    """`add_draft_pr(db_path) -> outbox id` of a synthetic reviewable `draft_pr` proposal."""

    def add(db_path: Path) -> int:
        conn = connect(db_path)
        try:
            now = iso(utcnow())
            cur = conn.execute(
                "INSERT INTO outbox (run_id, kind, source, key, mode, outcome, payload_json,"
                " created_at, updated_at) VALUES ('pr-run-1', 'draft_pr', 'fake', 'PR-1',"
                " 'shadow', 'shadowed', '{\"revision\": \"pr-rev-1\"}', ?, ?)",
                (now, now),
            )
            assert cur.lastrowid is not None
            # The built spec it belongs to: the inbox shows a fix's own draft_pr row only.
            conn.execute(
                "INSERT INTO fix_specs (source, key, revision, run_id, repo, status, spec_json,"
                " outbox_id, created_at, updated_at) VALUES ('fake', 'PR-1', 'pr-rev-1',"
                " 'pr-spec-run-1', 'acme-api', 'built', '{}', ?, ?, ?)",
                (cur.lastrowid, now, now),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    return add
