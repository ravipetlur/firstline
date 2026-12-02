"""The app shell: every view renders, static assets, filters, the busy-database path."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

import firstline.ui.db as ui_db
from firstline.autonomy import ActionKind, Mode
from firstline.config import FirstlineConfig
from firstline.store.settings import SettingsStore
from firstline.ui.filters import age_tag, clock, short_rev, time_tag, usd
from firstline.ui.server import create_app, db_call

from .conftest import TEST_SECRET, MakeClient

VIEWS = {
    "/inbox": "Review Inbox",
    "/tickets": "Tickets",
    "/autonomy": "Autonomy",
    "/metrics": "Metrics",
    "/spend": "Spend",
}
UI = Path(__file__).resolve().parents[2] / "packages" / "firstline" / "src" / "firstline" / "ui"
FONTS = [
    "bricolage-grotesque-latin.woff2",
    "bricolage-grotesque-latin-ext.woff2",
    "schibsted-grotesk-latin.woff2",
    "schibsted-grotesk-latin-ext.woff2",
    "geist-mono-latin.woff2",
    "geist-mono-latin-ext.woff2",
    "geist-mono-symbols2.woff2",
]
LICENSES = ["OFL-BricolageGrotesque.txt", "OFL-SchibstedGrotesk.txt", "OFL-GeistMono.txt"]


def strip_of(html: str) -> str:
    """The status strip's markup only."""
    found = re.search(r'<footer[^>]*data-testid="status-strip".*?</footer>', html, re.S)
    assert found, "no status strip"
    return found.group(0)


def test_every_view_renders_on_empty_db(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db)
    for path, title in VIEWS.items():
        res = client.get(path)
        assert res.status_code == 200, path
        assert res.headers["content-type"].startswith("text/html")
        html = res.text
        assert 'data-testid="status-strip"' in html
        assert '<kbd class="key">⌘K</kbd>' in html
        assert "Stop everything" in html
        assert f'<h1 class="view-title">{title}</h1>' in html, path
        assert f'data-view="{path[1:]}"' in html
        assert "$0.00 / $40.00" in html
        assert "<script>" not in html  # CSP: no inline scripts
    root = client.get("/", follow_redirects=False)
    assert root.status_code == 303
    assert root.headers["location"] == "/inbox"


def test_every_view_renders_on_replay_db(make_client: MakeClient, db: Path) -> None:
    client = make_client(db)
    for path in VIEWS:
        res = client.get(path)
        assert res.status_code == 200, path
        assert re.search(r"review\s*<b[^>]*>[1-9]\d*</b>", strip_of(res.text)), path


def test_unknown_route_is_404_page(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db)
    res = client.get("/nope")
    assert res.status_code == 404
    assert "text/html" in res.headers["content-type"]
    as_json = client.get("/nope", headers={"Accept": "application/json"})
    assert as_json.status_code == 404
    assert as_json.json()["ok"] is False


def test_strip_shows_kill_switch_engaged(
    make_client: MakeClient, empty_db: Path, cfg: FirstlineConfig
) -> None:
    conn = ui_db.connect(empty_db)
    at = datetime(2026, 12, 2, 14, 2, tzinfo=UTC)
    SettingsStore(conn, clock=lambda: at).set_kill_switch(True, actor="ui:maya")
    conn.close()
    html = make_client(empty_db).get("/inbox").text
    assert '<body class="killed"' in html
    assert "KILLED" in html and "by maya" in html
    assert '<time datetime="2026-12-02T14:02:00.000000Z">14:02Z</time>' in html
    assert "nothing is being written" in html
    assert "Resume" in html
    assert "Stop everything" not in strip_of(html)

    on = cfg.model_copy(update={"safety": cfg.safety.model_copy(update={"kill_switch": True})})
    fresh = ui_db.connect(empty_db)
    SettingsStore(fresh).set_kill_switch(False, actor="ui:maya")
    fresh.close()
    html = make_client(empty_db, cfg=on).get("/inbox").text
    assert '<body class="killed"' in html
    assert "set in firstline.yaml" in html
    assert "data-resume" not in html  # cannot resume from the UI


def test_hostile_kill_actor_is_escaped(make_client: MakeClient, empty_db: Path) -> None:
    conn = ui_db.connect(empty_db)
    SettingsStore(conn).set_kill_switch(True, actor="ui:<img src=x onerror=alert(1)>")
    conn.close()
    html = make_client(empty_db).get("/inbox").text
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html


def test_strip_modes_follow_settings(make_client: MakeClient, empty_db: Path) -> None:
    conn = ui_db.connect(empty_db)
    SettingsStore(conn).set_autonomy(ActionKind.INTERNAL_NOTE, Mode.SUGGEST, actor="ui:maya")
    conn.close()
    html = make_client(empty_db).get("/inbox").text
    strip = strip_of(html)
    assert strip.count("stage-shadow") == len(ActionKind) - 1
    assert strip.count("stage-suggest") == 1


def test_strip_shows_investigation_note(make_client: MakeClient, empty_db: Path) -> None:
    strip = strip_of(make_client(empty_db).get("/inbox").text)
    chip = re.search(
        r'<li class="strip-mode" title="investigation_note: [^"]*">.*?</li>', strip, re.S
    )
    assert chip, strip
    assert '<span class="strip-kind">investigation</span>' in chip.group(0)
    assert "stage-shadow" in chip.group(0)


def test_static_fonts_and_licenses_served(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db)
    for name in FONTS:
        res = client.get(f"/static/fonts/{name}")
        assert res.status_code == 200, name
        assert res.headers["content-type"] == "font/woff2"
        assert res.content[:4] == b"wOF2"
    for name in LICENSES:
        res = client.get(f"/static/fonts/{name}")
        assert res.status_code == 200
        assert "SIL Open Font License" in res.text
    assert "SIL Open Font License" in client.get("/static/fonts/OFL-GeistMono.txt").text
    css = client.get("/static/app.css").text
    assert "fonts.googleapis.com" not in css and "gstatic" not in css
    referenced = set(re.findall(r'url\("fonts/([^"]+)"\)', css))
    assert referenced == set(FONTS)
    for script in ["app.js", "theme.js"]:
        res = client.get(f"/static/{script}")
        assert res.status_code == 200
        assert "javascript" in res.headers["content-type"]


def test_no_external_urls_in_templates_or_assets() -> None:
    files = [*(UI / "templates").glob("*.html"), *(UI / "static").glob("*.css")]
    files += list((UI / "static").glob("*.js"))
    assert len(files) >= 8
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text, path.name
    readme = (UI / "static" / "fonts" / "README.md").read_text(encoding="utf-8")
    for name in [*FONTS, *LICENSES]:
        assert name in readme


def test_css_defines_every_design_token() -> None:
    css = (UI / "static" / "app.css").read_text(encoding="utf-8")
    light = {
        "--bg": "#F6F7F9",
        "--surface": "#FFFFFF",
        "--surface-2": "#EEF0F3",
        "--ink": "#101318",
        "--muted": "#5D6470",
        "--rule": "#E1E4E9",
        "--accent": "#D61F69",
        "--useful": "#0B8F78",
        "--wrong": "#D93D2B",
        "--warn": "#B26B00",
        "--hazard": "#FFD400",
        "--hazard-ink": "#111111",
    }
    dark = {
        "--bg": "#0C0E11",
        "--surface": "#14171C",
        "--surface-2": "#1B1F25",
        "--ink": "#E8EBF0",
        "--muted": "#8B93A1",
        "--rule": "#262B33",
        "--accent": "#FF5C9A",
        "--useful": "#33D1B0",
        "--wrong": "#FF6B57",
        "--warn": "#F0A73A",
        "--hazard": "#FFD84D",
        "--hazard-ink": "#111111",
    }
    for token, value in [*light.items(), *dark.items()]:
        assert f"{token}: {value};" in css, (token, value)
    assert "prefers-color-scheme: dark" in css
    assert '[data-theme="dark"]' in css
    assert "prefers-reduced-motion" in css


def test_color_scheme_follows_each_theme() -> None:
    """Scrollbars and form controls follow the theme: every theme block sets `color-scheme`."""
    css = re.sub(
        r"/\*.*?\*/", "", (UI / "static" / "app.css").read_text(encoding="utf-8"), flags=re.S
    )
    blocks = dict(re.findall(r"([^{}]+?)\s*\{([^{}]*)\}", css))
    expected = {
        ":root": "light",
        ':root:not([data-theme="light"])': "dark",
        ':root[data-theme="dark"]': "dark",
        ':root[data-theme="light"]': "light",
    }
    for selector, scheme in expected.items():
        body = next((b for s, b in blocks.items() if s.strip() == selector), None)
        assert body is not None, selector
        assert f"color-scheme: {scheme};" in body, selector


def test_favicon(make_client: MakeClient, empty_db: Path) -> None:
    client = make_client(empty_db)
    html = client.get("/inbox").text
    assert '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">' in html
    for path in ("/favicon.ico", "/static/favicon.svg"):
        res = client.get(path)
        assert res.status_code == 200, path
        assert res.headers["content-type"].startswith("image/svg+xml"), path
        assert res.text.lstrip().startswith("<svg"), path
        assert res.headers["x-content-type-options"] == "nosniff", path
        assert "default-src 'self'" in res.headers["content-security-policy"], path
    # Token mode: the icon is public, like /static, so the login page has one too.
    anon = make_client(empty_db, token="s3cret-token")
    res = anon.get("/favicon.ico", follow_redirects=False)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/svg+xml")


def test_stage_labels_keep_their_case(make_client: MakeClient, empty_db: Path) -> None:
    """DESIGN.md: `SHADOW · not written`; the mode word in caps, the rest as written."""
    css = re.sub(
        r"/\*.*?\*/", "", (UI / "static" / "app.css").read_text(encoding="utf-8"), flags=re.S
    )
    rules = dict(re.findall(r"([^{}]+?)\s*\{([^{}]*)\}", css))
    stage = next(body for selector, body in rules.items() if selector.strip() == ".stage")
    assert "text-transform" not in stage
    html = make_client(empty_db).get("/autonomy").text
    assert '<span class="stage stage-shadow" title="SHADOW · not written">SHADOW · not written' in (
        html
    )


def test_accent_tab_only_on_suggest_stage() -> None:
    """DESIGN.md keeps the 3px accent tab for the `suggest` stage; nothing else gets a side tab."""
    css = re.sub(
        r"/\*.*?\*/", "", (UI / "static" / "app.css").read_text(encoding="utf-8"), flags=re.S
    )
    tabbed = [
        selector.strip()
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if re.search(r"border-left:\s*[2-9]px", body)
    ]
    assert tabbed == [".stage-suggest"]


def test_filters() -> None:
    assert usd(Decimal("0.84")) == "$0.84"
    assert usd(Decimal("40")) == "$40.00"
    assert usd(Decimal("1234.5")) == "$1,234.50"
    assert usd(Decimal("0.0042")) == "$0.0042"
    assert usd(Decimal("0.00004")) == "$0.0000"
    assert usd(Decimal("0")) == "$0.00"
    assert usd(Decimal("0.01")) == "$0.01"
    assert usd("0.125") == "$0.13"
    # places= fixes the precision, so a column of ledger-sized amounts reads uniformly.
    assert usd(Decimal("0.01"), places=4) == "$0.0100"
    assert usd(Decimal("0.0066"), places=4) == "$0.0066"
    assert usd(Decimal("1234.5"), places=4) == "$1,234.5000"
    assert usd(Decimal("0.00004"), places=4) == "$0.0000"
    assert usd(None, places=4) == "$0.0000"
    assert usd(Decimal("0.84"), places=2) == "$0.84"
    assert short_rev("2ebc0b83d3c2e14bf492a05bb247f5d84eaf414b01ea87e72cd5b28f92275368") == (
        "2ebc0b…5368"
    )
    assert short_rev("rev-a") == "rev-a"
    assert short_rev("abcdef123456") == "abcdef123456"
    assert clock(291) == "4:51"
    assert clock(0) == "0:00"
    assert clock(59.9) == "0:59"
    assert clock(3725) == "62:05"
    tag = time_tag("2026-12-02T14:02:00.000000Z")
    assert isinstance(tag, Markup)
    assert tag == '<time datetime="2026-12-02T14:02:00.000000Z">14:02Z</time>'
    aware = datetime(2026, 12, 2, 9, 5, tzinfo=UTC)
    assert time_tag(aware) == '<time datetime="2026-12-02T09:05:00.000000Z">09:05Z</time>'
    assert time_tag("2026-12-02T15:02:00+01:00").endswith(">14:02Z</time>")
    assert time_tag(None) == ""
    hostile = time_tag('"><script>x</script>')
    assert "<script>" not in hostile and "&lt;script&gt;" in hostile
    now = datetime(2026, 12, 2, 14, 4, 30, tzinfo=UTC)
    stamp = "2026-12-02T14:00:00.000000Z"
    assert age_tag(stamp, now) == f'<time datetime="{stamp}" data-age>4m ago</time>'
    assert age_tag("2026-12-02T14:04:10.000000Z", now).endswith(">just now</time>")
    assert age_tag("2026-12-02T11:00:00.000000Z", now).endswith(">3h ago</time>")
    assert age_tag("2026-11-29T14:00:00.000000Z", now).endswith(">3d ago</time>")
    assert age_tag(None, now) == ""


def test_busy_database_is_503(
    cfg: FirstlineConfig,
    empty_db: Path,
    csrf: Callable[[TestClient], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def quick_connect(path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=0.1)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=100")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    monkeypatch.setattr(ui_db, "connect", quick_connect)

    async def endpoint(request: Request) -> Response:
        await db_call(request, lambda c: c.execute("INSERT INTO settings VALUES ('t','1','x')"))
        return PlainTextResponse("written")

    app = create_app(cfg, db_path=empty_db, default_reviewer="sam", secret=TEST_SECRET)
    app.router.routes.append(Route("/_t", endpoint, methods=["POST"]))
    client = TestClient(app, base_url="http://127.0.0.1")
    token = csrf(client)

    holder = sqlite3.connect(str(empty_db), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        res = client.post("/_t", headers={"X-CSRF-Token": token})
        as_json = client.post("/_t", headers={"X-CSRF-Token": token, "Accept": "application/json"})
        elapsed = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert res.status_code == 503
    assert "Database busy, try again." in res.text
    assert as_json.status_code == 503
    assert as_json.json() == {"ok": False, "error": "Database busy, try again."}
    assert elapsed < 3
    after = client.post("/_t", headers={"X-CSRF-Token": token})
    assert after.status_code == 200 and after.text == "written"
    client.close()
