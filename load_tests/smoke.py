"""Reduced-scale smoke runner for POST /api/v1/agent/query (design.md section 21, M10).

Not a KPI-31..36 or 50K measurement. Synthetic tenants and queries only.

    .venv/bin/python -m load_tests.smoke --base-url http://localhost:8000 \
        --workers 8 --duration 20 --tenants tenant_smoke_a,tenant_smoke_b,tenant_smoke_c
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import secrets
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

CLAIMS = "reduced-scale smoke; no KPI-31..36 or 50K claim"
ENDPOINT = "/api/v1/agent/query"
DEFAULT_TENANTS = "tenant_smoke_a,tenant_smoke_b,tenant_smoke_c"
QUERIES = (
    "synthetic: what are the steps to provision a new tenant?",
    "synthetic: which subscription tiers exist?",
    "synthetic: when is the standard maintenance window?",
)
RESULTS_DIR = Path(__file__).resolve().parent.parent / "docs" / "results"


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile (no interpolation). None for an empty sample."""
    if not values:
        return None
    if not 0 <= pct <= 100:
        raise ValueError("pct must be within [0, 100]")
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def is_leak(request_tenant: str, body: Any) -> bool:
    """True when the response does not echo exactly the requesting tenant."""
    return not isinstance(body, dict) or body.get("tenant_id") != request_tenant


def summarise(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """samples: {"latency_ms": float, "status_code": int|None, "leak": bool, "error": str|None}."""
    lat = [s["latency_ms"] for s in samples if s.get("status_code") is not None]
    codes = Counter(str(s["status_code"]) for s in samples if s.get("status_code") is not None)
    errors = sum(1 for s in samples if s.get("error"))
    non_2xx = sum(
        1 for s in samples if s.get("status_code") is None or not 200 <= s["status_code"] < 300
    )

    def r(v: float | None) -> float | None:
        return None if v is None else round(v, 3)

    return {
        "requests": len(samples),
        "status_codes": dict(codes),
        "transport_errors": errors,
        "non_2xx": non_2xx,
        "leak_count": sum(1 for s in samples if s.get("leak")),
        "latency_ms": {
            "p50": r(percentile(lat, 50)),
            "p95": r(percentile(lat, 95)),
            "p99": r(percentile(lat, 99)),
            "max": r(max(lat)) if lat else None,
        },
    }


def new_run_id(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"


def build_artifact(
    run_id: str, params: dict[str, Any], summary: dict[str, Any], elapsed_s: float
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "date_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "claims": CLAIMS,
        "host": {
            "logical_cpus": os.cpu_count(),
            "platform": platform.platform(),
            "python": platform.python_version(),
        },
        "parameters": params,
        "elapsed_s": round(elapsed_s, 3),
        **summary,
    }


def write_artifact(artifact: dict[str, Any], out_dir: Path = RESULTS_DIR) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"m10_smoke_{artifact['run_id']}.json"
    path.write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")
    return path


async def _worker(
    client: httpx.AsyncClient, idx: int, tenants: list[str], deadline: float, out: list[dict]
) -> None:
    n = 0
    while time.monotonic() < deadline:
        tenant = tenants[(idx + n) % len(tenants)]
        payload = {
            "tenant_id": tenant,
            "user_id": f"smoke_user_{idx}",
            "query": QUERIES[n % len(QUERIES)],
        }
        n += 1
        start = time.perf_counter()
        sample: dict[str, Any] = {"status_code": None, "leak": False, "error": None}
        try:
            resp = await client.post(ENDPOINT, json=payload, headers={"X-Tenant-ID": tenant})
            sample["latency_ms"] = (time.perf_counter() - start) * 1000
            sample["status_code"] = resp.status_code
            if resp.status_code == 200:
                try:
                    body = resp.json()
                except ValueError:
                    body = None
                sample["leak"] = is_leak(tenant, body)
        except httpx.HTTPError as exc:
            sample["latency_ms"] = (time.perf_counter() - start) * 1000
            sample["error"] = type(exc).__name__
        out.append(sample)


async def run_smoke(
    client: httpx.AsyncClient, workers: int, duration: float, tenants: list[str]
) -> tuple[dict[str, Any], float]:
    samples: list[dict[str, Any]] = []
    start = time.monotonic()
    deadline = start + duration
    await asyncio.gather(*(_worker(client, i, tenants, deadline, samples) for i in range(workers)))
    return summarise(samples), time.monotonic() - start


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://localhost:8000"))
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--duration", type=float, default=10.0, help="seconds")
    p.add_argument("--tenants", default=DEFAULT_TENANTS, help="comma-separated synthetic ids")
    p.add_argument("--out-dir", type=Path, default=RESULTS_DIR)
    return p.parse_args(argv)


async def _main(args: argparse.Namespace) -> int:
    tenants = [t.strip() for t in args.tenants.split(",") if t.strip()]
    if not tenants or args.workers < 1 or args.duration <= 0:
        print("need >=1 tenant, >=1 worker, duration > 0", file=sys.stderr)
        return 2
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30.0) as client:
        summary, elapsed = await run_smoke(client, args.workers, args.duration, tenants)
    params = {
        "base_url": args.base_url,
        "workers": args.workers,
        "duration_s": args.duration,
        "tenants": tenants,
    }
    path = write_artifact(build_artifact(new_run_id(), params, summary, elapsed), args.out_dir)
    print(f"artifact: {path}")
    print(json.dumps(summary, indent=2))
    if summary["leak_count"]:
        print("HARD FAILURE: cross-tenant leak detected", file=sys.stderr)
        return 1
    return 0 if summary["requests"] and not summary["non_2xx"] else 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
