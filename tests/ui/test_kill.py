"""The kill switch: engage, resume by typing, config switch, same switch as the CLI."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

import yaml
from httpx import Response
from starlette.testclient import TestClient
from typer.testing import CliRunner

from firstline.cli import app as cli_app
from firstline.config import FirstlineConfig
from firstline.store import SettingsStore, open_db
from firstline.ui.db import connect

from .conftest import MakeClient

Csrf = Callable[[TestClient], str]


def _json(client: TestClient, csrf: Csrf) -> dict[str, str]:
    return {"Accept": "application/json", "X-CSRF-Token": csrf(client)}


def _engage(client: TestClient, csrf: Csrf) -> Response:
    return client.post("/kill", data={"state": "on"}, headers=_json(client, csrf))


def _resume(client: TestClient, csrf: Csrf, confirm: str | None) -> Response:
    data = {"state": "off"} if confirm is None else {"state": "off", "confirm": confirm}
    return client.post("/kill", data=data, headers=_json(client, csrf))


def test_engage_and_strip(db: Path, make_client: MakeClient, csrf: Csrf) -> None:
    client = make_client(db)
    res = _engage(client, csrf)
    assert res.status_code == 200
    assert res.json() == {"ok": True, "on": True}
    page = client.get("/tickets").text
    assert 'class="killed"' in page
    assert "KILLED" in page and "by sam" in page and "nothing is being written" in page
    conn = connect(db)
    rows = conn.execute(
        "SELECT actor, detail_json FROM audit WHERE event = 'settings.set'"
        " AND json_extract(detail_json, '$.key') = 'kill_switch'"
    ).fetchall()
    conn.close()
    assert [(r["actor"], json.loads(r["detail_json"])) for r in rows] == [
        ("ui:sam", {"key": "kill_switch", "value": "on"})
    ]


def test_engage_by_form_redirects_to_same_origin_referer(
    db: Path, make_client: MakeClient, csrf: Csrf
) -> None:
    client = make_client(db)
    token = csrf(client)
    res = client.post(
        "/kill",
        data={"state": "on", "csrf": token},
        headers={"Referer": "http://127.0.0.1/tickets"},
        follow_redirects=False,
    )
    assert res.status_code == 303 and res.headers["location"] == "/tickets"
    res = client.post(
        "/kill",
        data={"state": "on", "csrf": token},
        headers={"Referer": "https://evil.example/x"},
        follow_redirects=False,
    )
    assert res.status_code == 303 and res.headers["location"] == "/autonomy"


def test_bad_state(db: Path, make_client: MakeClient, csrf: Csrf) -> None:
    client = make_client(db)
    res = client.post("/kill", data={"state": "maybe"}, headers=_json(client, csrf))
    assert res.status_code == 400


def test_resume_requires_typing_resume(db: Path, make_client: MakeClient, csrf: Csrf) -> None:
    client = make_client(db)
    _engage(client, csrf)
    for bad in (None, "", "yes"):
        res = _resume(client, csrf, bad)
        assert res.status_code == 409
        assert "Type resume to start writing again." in res.text
    assert "KILLED" in client.get("/inbox").text
    res = _resume(client, csrf, " Resume ")
    assert res.status_code == 200
    assert res.json() == {"ok": True, "on": False}
    assert "KILLED" not in client.get("/inbox").text


def test_config_kill_switch_cannot_resume(
    db: Path, cfg: FirstlineConfig, make_client: MakeClient, csrf: Csrf
) -> None:
    killed = cfg.model_copy(update={"safety": cfg.safety.model_copy(update={"kill_switch": True})})
    client = make_client(db, cfg=killed)
    page = client.get("/autonomy").text
    assert "KILLED" in page and "set in firstline.yaml" in page
    assert 'name="confirm"' not in page  # no resume form, on the panel or in the strip
    res = _resume(client, csrf, "resume")
    assert res.status_code == 409
    assert "The kill switch is on in firstline.yaml (safety.kill_switch). Turn it off there." in (
        res.text
    )


def test_unreadable_settings_offer_no_resume(db: Path, make_client: MakeClient) -> None:
    conn = connect(db)
    conn.execute("DROP TABLE settings")
    conn.close()
    page = make_client(db).get("/autonomy").text
    assert "Settings are unreadable, so Firstline treats the kill switch as on." in page
    assert 'name="confirm"' not in page


def _panel(page: str) -> str:
    found = re.search(r'<section class="kill-panel[^"]*".*?</section>', page, re.S)
    assert found, "no kill panel"
    return found.group(0)


def test_autonomy_page_panel(db: Path, make_client: MakeClient, csrf: Csrf) -> None:
    client = make_client(db)
    panel = _panel(client.get("/autonomy").text)
    assert '<h2 class="kill-label" id="kill-title">Kill switch</h2>' in panel
    assert '<p class="kill-head">Stop everything</p>' in panel
    assert (
        "Every action drops to shadow at once. Firstline keeps reading and proposing; nothing"
        ' reaches Jira or Slack until someone types <span class="mono">resume</span>.'
    ) in panel
    assert '<button type="submit" class="kill-btn">Stop everything</button>' in panel
    assert 'or hold <kbd class="key">⇧Esc</kbd> anywhere for 1s' in panel
    _engage(client, csrf)
    panel = _panel(client.get("/autonomy").text)
    assert '<p class="kill-head">Everything is stopped</p>' in panel
    assert "nothing is being written" in panel
    assert "Type resume to restart" in panel
    assert 'name="confirm"' in panel and 'name="state" value="off"' in panel
    assert '<button type="submit" class="kill-btn">Resume</button>' in panel


def test_same_switch_as_cli(tmp_path: Path, make_client: MakeClient, csrf: Csrf) -> None:
    runner = CliRunner()
    assert runner.invoke(cli_app, ["init", str(tmp_path)]).exit_code == 0
    cfg_path = tmp_path / "firstline.yaml"
    raw = yaml.safe_load(cfg_path.read_text())
    db_path = tmp_path / "shared.db"
    raw["store_path"] = str(db_path)
    cfg_path.write_text(yaml.safe_dump(raw))
    open_db(db_path).close()

    client = make_client(db_path)
    assert _engage(client, csrf).status_code == 200
    conn = open_db(db_path)
    assert SettingsStore(conn).kill_switch() is True
    conn.close()
    assert "KILLED" in client.get("/inbox").text
    result = runner.invoke(cli_app, ["kill", "off", "--config", str(cfg_path)])
    assert result.exit_code == 0, result.output
    assert "KILLED" not in client.get("/inbox").text
