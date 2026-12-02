import json
import sqlite3

import pytest

from firstline.autonomy import ActionKind, Mode
from firstline.store import SettingsStore, open_db
from firstline.store.settings import autonomy_key


def _store() -> tuple[sqlite3.Connection, SettingsStore]:
    conn = open_db(":memory:")
    return conn, SettingsStore(conn)


def test_override_roundtrip_and_key_format() -> None:
    conn, s = _store()
    assert autonomy_key(ActionKind.INTERNAL_NOTE) == "autonomy.internal_note"
    assert s.autonomy_override(ActionKind.INTERNAL_NOTE) is None
    s.set_autonomy(ActionKind.INTERNAL_NOTE, Mode.AUTO, actor="ui:maya")
    assert s.autonomy_override(ActionKind.INTERNAL_NOTE) is Mode.AUTO
    row = conn.execute("SELECT key, value FROM settings").fetchone()
    assert (row["key"], row["value"]) == ("autonomy.internal_note", "auto")


def test_set_autonomy_refuses_above_cap() -> None:
    conn, s = _store()
    with pytest.raises(ValueError):
        s.set_autonomy(ActionKind.DRAFT_PR, Mode.SUGGEST, actor="ui:maya")
    with pytest.raises(ValueError):
        s.set_autonomy(ActionKind.FIELD_SUGGESTION, Mode.AUTO, actor="ui:maya")
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 0


def test_set_autonomy_audits_from_to_and_evidence() -> None:
    conn, s = _store()
    s.set_autonomy(ActionKind.INTERNAL_NOTE, Mode.SUGGEST, actor="ui:maya")
    s.set_autonomy(
        ActionKind.INTERNAL_NOTE, Mode.AUTO, actor="ui:maya", evidence={"agreement": 0.95}
    )
    rows = conn.execute("SELECT * FROM audit WHERE event='autonomy.set' ORDER BY id").fetchall()
    assert len(rows) == 2
    assert json.loads(rows[0]["detail_json"])["from"] is None
    assert rows[1]["actor"] == "ui:maya"
    assert json.loads(rows[1]["detail_json"]) == {
        "kind": "internal_note",
        "from": "suggest",
        "to": "auto",
        "evidence": {"agreement": 0.95},
    }


def test_autonomy_mode_fails_closed() -> None:
    conn, s = _store()
    k = ActionKind.INTERNAL_NOTE
    assert s.autonomy_mode(k, Mode.SUGGEST) is Mode.SUGGEST
    s.set(autonomy_key(k), "turbo", actor="t")
    with pytest.raises(ValueError):
        s.autonomy_override(k)
    assert s.autonomy_mode(k, Mode.AUTO) is Mode.SHADOW
    assert s.autonomy_mode(k, Mode.OFF) is Mode.OFF
    conn.close()
    assert s.autonomy_mode(k, Mode.AUTO) is Mode.SHADOW
