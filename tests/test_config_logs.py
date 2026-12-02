from pathlib import Path
from typing import Any

import pytest

from firstline.config import ConfigError, LogsConfig, load_config

LOKI = {"type": "loki", "url": "https://loki.acme.example"}
BASE_QUERY: dict[str, Any] = {
    "backend": "loki",
    "description": "errors for a service",
    "template": '{app="${svc}"}',
    "params": {"svc": {}},
}


def logs(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"backends": {"loki": LOKI}, "queries": {"errs": dict(BASE_QUERY)}}
    data.update(over)
    return data


def query(**over: Any) -> dict[str, Any]:
    return logs(queries={"errs": {**BASE_QUERY, **over}})


ELASTIC = {"type": "elasticsearch", "url": "https://es.acme.example", "api_key": "env:ES_KEY"}
ES_QUERY: dict[str, Any] = {
    "backend": "es",
    "description": "d",
    "template": {"term": {"service.name": "${svc}"}},
    "indexes": ["logs-*"],
    "params": {"svc": {}},
}


def es(backend: dict[str, Any] | None = None, **over: Any) -> dict[str, Any]:
    return {
        "backends": {"es": backend or ELASTIC},
        "queries": {"errs": {**ES_QUERY, **over}},
    }


def test_minimal_logs_config_loads(tmp_path: Path) -> None:
    cfg = LogsConfig.model_validate(logs())
    assert cfg.max_window_hours == 24
    assert cfg.queries["errs"].params["svc"].type == "string"
    p = tmp_path / "c.yaml"
    p.write_text(
        "context_pack: ./cp\nsources:\n  - type: jira\n    site: https://jira.acme.example\n"
        "    email: b@example.com\n    token: env:T\n    projects: [SUP]\n"
    )
    assert load_config(p).logs is None


def test_tenant_for() -> None:
    cfg = LogsConfig.model_validate(logs(tenants={"Acme Example": "acme"}))
    assert cfg.tenant_for("Acme Example") == "acme"
    assert cfg.tenant_for("acme example") is None
    assert cfg.tenant_for(None) is None


def test_is_tenant_scoped() -> None:
    scoped = {**BASE_QUERY, "template": '{app="${svc}", tenant="${tenant}"}'}
    cfg = LogsConfig.model_validate(logs(queries={"errs": BASE_QUERY, "scoped": scoped}))
    assert cfg.is_tenant_scoped("scoped") is True
    assert cfg.is_tenant_scoped("errs") is False


BAD: list[tuple[str, dict[str, Any]]] = [
    ("unknown backend", query(backend="nope")),
    ("undeclared placeholder", query(template='{app="${svc}", x="${other}"}')),
    ("unused param", query(params={"svc": {}, "extra": {}})),
    ("tenant param", query(params={"svc": {}, "tenant": {}})),
    ("unquoted", query(template="{app=${svc}}")),
    ("loki not selector", query(template='app="${svc}"')),
    ("dict for loki", query(template={"term": {"a": "${svc}"}})),
    ("str for es", es(template='{"a": "${svc}"}')),
    ("es no indexes", es(indexes=[])),
    ("bad index", es(indexes=["../x"])),
    ("enum bad value", query(params={"svc": {"type": "enum", "values": ['a"b']}})),
    ("values on string", query(params={"svc": {"values": ["a"]}})),
    ("min > max", query(params={"svc": {"type": "int", "minimum": 5, "maximum": 1}})),
    ("filter placeholder", query(error_filter='|= "${x}"')),
    ("tenant newline", logs(tenants={"Acme": "acme corp\n"})),
    ("es both auth", es(backend={**ELASTIC, "username": "u", "password": "env:P"})),
    ("loki username no token", logs(backends={"loki": {**LOKI, "username": "u"}})),
    (
        "datadog site",
        logs(
            backends={
                "loki": {
                    "type": "datadog",
                    "site": "evil.example",
                    "api_key": "env:A",
                    "app_key": "env:B",
                }
            }
        ),
    ),
]


@pytest.mark.parametrize("data", [b[1] for b in BAD], ids=[b[0] for b in BAD])
def test_rejects_bad_query_configs(data: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        LogsConfig.model_validate(data)


def test_indexes_loki_rejected_datadog_accepted() -> None:
    with pytest.raises(ValueError):
        LogsConfig.model_validate(query(indexes=["logs-*"]))
    dd = {"type": "datadog", "api_key": "env:A", "app_key": "env:B"}
    cfg = LogsConfig.model_validate(
        {
            "backends": {"dd": dd},
            "queries": {"q": {**BASE_QUERY, "backend": "dd", "indexes": ["main"]}},
        }
    )
    assert cfg.queries["q"].indexes == ["main"]


def test_valid_elasticsearch_and_enum_int_params() -> None:
    cfg = LogsConfig.model_validate(
        es(
            params={
                "svc": {"type": "enum", "values": ["a", "b"]},
                "n": {"type": "int", "minimum": 1, "maximum": 5},
            },
            template={"bool": {"must": [{"term": {"s": "${svc}"}}, {"range": {"n": "${n}"}}]}},
        )
    )
    assert cfg.queries["errs"].indexes == ["logs-*"]


def test_load_config_reports_config_error(tmp_path: Path) -> None:
    p = tmp_path / "c.yaml"
    p.write_text(
        "context_pack: ./cp\nsources:\n  - type: jira\n    site: https://jira.acme.example\n"
        "    email: b@example.com\n    token: env:T\n    projects: [SUP]\n"
        "logs:\n  backends:\n    loki: {type: loki, url: 'https://l.acme.example'}\n"
        "  queries:\n    q: {backend: nope, description: d, template: '{a=\"b\"}'}\n"
    )
    with pytest.raises(ConfigError, match="backend"):
        load_config(p)
