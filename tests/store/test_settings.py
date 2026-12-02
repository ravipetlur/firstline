import json

import pytest

from firstline.store import SettingsStore, open_db


def test_kill_switch_default_off_and_set_audited() -> None:
    conn = open_db(":memory:")
    s = SettingsStore(conn)
    assert s.kill_switch() is False
    s.set_kill_switch(True, actor="ravi")
    assert s.kill_switch() is True
    s.set_kill_switch(False, actor="ravi")
    assert s.kill_switch() is False
    rows = conn.execute("SELECT actor, event, detail_json FROM audit ORDER BY id").fetchall()
    assert [r["event"] for r in rows] == ["settings.set"] * 2
    assert rows[0]["actor"] == "ravi"
    assert json.loads(rows[0]["detail_json"]) == {"key": "kill_switch", "value": "on"}


def test_get_default_and_set() -> None:
    s = SettingsStore(open_db(":memory:"))
    assert s.get("x") is None and s.get("x", "d") == "d"
    s.set("x", "1", actor="t")
    assert s.get("x") == "1"


def test_kill_switch_fails_closed(caplog) -> None:  # type: ignore[no-untyped-def]
    conn = open_db(":memory:")
    s = SettingsStore(conn)
    conn.close()
    with caplog.at_level("WARNING"):
        assert s.kill_switch() is True
    assert "kill switch" in caplog.text


def test_kill_switch_odd_values_read_as_on() -> None:
    conn = open_db(":memory:")
    s = SettingsStore(conn)
    for bad in ["ON", "yes", "", "true", "Off "]:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value, updated_at)"
            " VALUES ('kill_switch', ?, 'x')",
            (bad,),
        )
        assert s.kill_switch() is True, bad
    conn.execute("UPDATE settings SET value='off'")
    assert s.kill_switch() is False


def test_set_kill_switch_key_validates_and_normalizes() -> None:
    s = SettingsStore(open_db(":memory:"))
    s.set("kill_switch", "ON", actor="t")
    assert s.get("kill_switch") == "on" and s.kill_switch() is True
    for bad in ["yes", "", "garbage"]:
        with pytest.raises(ValueError):
            s.set("kill_switch", bad, actor="t")
    assert s.get("kill_switch") == "on"


def test_audit_omits_value_except_for_kill_switch() -> None:
    conn = open_db(":memory:")
    s = SettingsStore(conn)
    s.set("api_token", "hunter2-secret", actor="t")
    s.set("kill_switch", "on", actor="t")
    rows = conn.execute("SELECT detail_json FROM audit ORDER BY id").fetchall()
    assert "hunter2" not in rows[0]["detail_json"]
    assert json.loads(rows[0]["detail_json"]) == {"key": "api_token", "value": "changed"}
    assert json.loads(rows[1]["detail_json"]) == {"key": "kill_switch", "value": "on"}
