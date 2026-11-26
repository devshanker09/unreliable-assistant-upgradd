"""M8 infra files parse and agree with the code (they were NOT run: no Docker access here)."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def load(rel: str):
    return yaml.safe_load((ROOT / rel).read_text())


def test_collector_pipeline_matches_design_12():
    c = load("infra/otel-collector.yaml")
    assert c["receivers"]["otlp"]["protocols"]["grpc"]["endpoint"].endswith(":4317")
    pipes = c["service"]["pipelines"]
    assert pipes["traces"]["exporters"] == ["otlp/tempo"] and pipes["metrics"]["exporters"] == [
        "prometheus"
    ]


def test_compose_observability_services_are_opt_in_and_bind_localhost():
    svc = load("docker-compose.yml")["services"]
    for name in ("otel-collector", "tempo", "prometheus", "grafana"):
        assert svc[name]["profiles"] == ["observability"]
        assert all(p.startswith("127.0.0.1:") for p in svc[name].get("ports", []))
    assert "${GRAFANA_ADMIN_PASSWORD" in svc["grafana"]["environment"]["GF_SECURITY_ADMIN_PASSWORD"]
    assert "postgres" in svc and "profiles" not in svc["postgres"]  # core stack unchanged
    assert "GRAFANA_ADMIN_PASSWORD" in (ROOT / ".env.example").read_text()


def test_alert_rules_cover_the_runbook_and_use_known_metrics():
    rules = {
        r["alert"]: r for g in load("infra/prometheus/alerts.yml")["groups"] for r in g["rules"]
    }
    assert set(rules) == {"LatencyBreach", "HallucinationSurge", "McpServerHang"}
    assert "> 550" in rules["LatencyBreach"]["expr"] and rules["LatencyBreach"]["for"] == "30s"
    assert "< 0.90" in rules["HallucinationSurge"]["expr"]
    assert "> 0.01" in rules["McpServerHang"]["expr"]
    metrics_src = (ROOT / "observability" / "metrics.py").read_text()
    for base in ("ua_request_duration", "ua_faithfulness", "ua_tool_calls"):
        assert base in metrics_src


def test_dashboard_and_datasources_are_valid():
    d = json.loads((ROOT / "infra/grafana/dashboards/overview.json").read_text())
    assert d["panels"] and "targets are not achievements" in d["description"].lower()
    ds = {
        x["name"]
        for x in load("infra/grafana/provisioning/datasources/datasources.yml")["datasources"]
    }
    assert ds == {"Prometheus", "Tempo"}
    assert (
    )


def test_mcp_config_endpoint_matches_collector_port():
    cfg = json.loads((ROOT / "mcp_config.json").read_text())
    exporter = next(p for p in cfg["plugins"] if p["name"] == "otel_exporter")
    assert exporter["endpoint"].endswith(":4317")
