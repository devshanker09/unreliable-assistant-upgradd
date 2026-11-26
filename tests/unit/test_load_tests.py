"""M10: pure logic of load_tests/smoke.py, plan files, and an in-process end-to-end smoke."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest

from load_tests import smoke

ROOT = Path(__file__).resolve().parents[2]


def test_percentile_nearest_rank() -> None:
    vals = [float(i) for i in range(1, 101)]
    assert smoke.percentile(vals, 50) == 50.0
    assert smoke.percentile(vals, 95) == 95.0
    assert smoke.percentile(vals, 99) == 99.0
    assert smoke.percentile([7.0], 99) == 7.0
    assert smoke.percentile([], 50) is None
    with pytest.raises(ValueError):
        smoke.percentile(vals, 101)


def test_leak_detection() -> None:
    assert not smoke.is_leak("t1", {"tenant_id": "t1"})
    assert smoke.is_leak("t1", {"tenant_id": "t2"})
    assert smoke.is_leak("t1", {})
    assert smoke.is_leak("t1", None)


def test_summarise_counts_leaks_and_errors() -> None:
    samples = [
        {"latency_ms": 10.0, "status_code": 200, "leak": False, "error": None},
        {"latency_ms": 20.0, "status_code": 200, "leak": True, "error": None},
        {"latency_ms": 30.0, "status_code": 500, "leak": False, "error": None},
        {"latency_ms": 1.0, "status_code": None, "leak": False, "error": "ConnectError"},
    ]
    s = smoke.summarise(samples)
    assert s["requests"] == 4
    assert s["leak_count"] == 1
    assert s["non_2xx"] == 2
    assert s["transport_errors"] == 1
    assert s["status_codes"] == {"200": 2, "500": 1}
    assert s["latency_ms"]["p50"] == 20.0


def test_artifact_has_disclaimer(tmp_path: Path) -> None:
    run_id = smoke.new_run_id()
    art = smoke.build_artifact(run_id, {"workers": 1}, smoke.summarise([]), 0.1)
    path = smoke.write_artifact(art, tmp_path)
    assert path.name == f"m10_smoke_{run_id}.json"
    data = json.loads(path.read_text())
    assert data["claims"] == "reduced-scale smoke; no KPI-31..36 or 50K claim"
    assert data["run_id"] == run_id and data["date_utc"]
    assert data["host"]["logical_cpus"] and "leak_count" in data


def test_jmx_parses_and_has_blueprint_values() -> None:
    path = ROOT / "load_tests" / "jmeter_50k_plan.jmx"
    ET.parse(path)  # noqa: S314 - our own file
    text = path.read_text()
    for needle in ("5000", "180", "600", "0.92", "ConstantThroughputTimer", "BackendListener"):
        assert needle in text


def test_k6_has_exact_thresholds() -> None:
    text = (ROOT / "load_tests" / "k6_50k_load.js").read_text()
    for needle in (
        "p(50)<250",
        "p(95)<450",
        "p(99)<600",
        "rate<0.0005",
        "rate>0.999",
        "'2m', target: 10000",
        "'3m', target: 50000",
        "'5m', target: 50000",
        "'2m', target: 0",
        "X-Tenant-ID",
        "/api/v1/agent/query",
    ):
        assert needle in text


def _fake_app(leak: bool):
    async def app(scope, receive, send):
        assert scope["type"] == "http"
        msg = await receive()
        body = json.loads(msg.get("body") or b"{}")
        tenant = "other_tenant" if leak else body["tenant_id"]
        out = json.dumps({"tenant_id": tenant, "status": "ANSWERED", "faithfulness": 0.95}).encode()
        await send(
            {"type": "http.response.start", "status": 200,
             "headers": [(b"content-type", b"application/json")]}
        )
        await send({"type": "http.response.body", "body": out})

    return app


async def _run(leak: bool):
    transport = httpx.ASGITransport(app=_fake_app(leak))
    async with httpx.AsyncClient(transport=transport, base_url="http://fake") as client:
        return await smoke.run_smoke(client, 3, 0.3, ["t_a", "t_b"])


async def test_end_to_end_no_leak() -> None:
    summary, _ = await _run(False)
    assert summary["requests"] > 0
    assert summary["leak_count"] == 0
    assert summary["non_2xx"] == 0
    assert summary["latency_ms"]["p99"] is not None


async def test_end_to_end_leak_detected() -> None:
    summary, _ = await _run(True)
    assert summary["leak_count"] == summary["requests"] > 0
