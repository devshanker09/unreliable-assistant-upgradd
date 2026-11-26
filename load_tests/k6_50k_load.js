// k6 load test per design.md section 21 (Milestone 10).
// NOT EXECUTED in this repository: no k6 run artifact exists in docs/results/.
// 50,000 VUs needs a distributed generator and a scaled deployment (A-20, A-32).
// Any result must state which LLM was used (real OpenRouter / stubbed / self-hosted).
//
// Usage:
//   k6 run load_tests/k6_50k_load.js
//   BASE_URL=http://host:8000 TENANTS=tenant_a,tenant_b k6 run load_tests/k6_50k_load.js
//   SMOKE=1 k6 run load_tests/k6_50k_load.js     # 10 VUs, 30 s, reduced scale
import http from 'k6/http';
import { check } from 'k6';

const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';
const SMOKE = __ENV.SMOKE === '1';
// Synthetic tenants only. Comma-separated override via TENANTS.
const TENANTS = (__ENV.TENANTS || 'tenant_load_a,tenant_load_b,tenant_load_c,tenant_load_d')
  .split(',').map((t) => t.trim()).filter((t) => t.length > 0);
// Synthetic queries only; never real tenant data.
const QUERIES = [
  'synthetic: what are the steps to provision a new tenant?',
  'synthetic: which subscription tiers exist?',
  'synthetic: when is the standard maintenance window?',
];

const FULL_STAGES = [
  { duration: '2m', target: 10000 },
  { duration: '3m', target: 50000 },
  { duration: '5m', target: 50000 },
  { duration: '2m', target: 0 },
];
const SMOKE_STAGES = [
  { duration: '10s', target: 10 },
  { duration: '15s', target: 10 },
  { duration: '5s', target: 0 },
];

export const options = {
  stages: SMOKE ? SMOKE_STAGES : FULL_STAGES,
  thresholds: {
    // Blueprint uses p(50)<250; KPI-31 is stricter (<= 240 ms) and is used in the scorecard.
    http_req_duration: ['p(50)<250', 'p(95)<450', 'p(99)<600'],
    http_req_failed: ['rate<0.0005'],
    checks: ['rate>0.999'],
  },
};

export default function () {
  const tenant = TENANTS[Math.floor(Math.random() * TENANTS.length)];
  const payload = JSON.stringify({
    tenant_id: tenant,
    user_id: `user_${__VU}`,
    query: QUERIES[Math.floor(Math.random() * QUERIES.length)],
  });
  const res = http.post(`${BASE_URL}/api/v1/agent/query`, payload, {
    headers: { 'Content-Type': 'application/json', 'X-Tenant-ID': tenant },
  });

  let body = null;
  try {
    body = res.json();
  } catch (e) {
    body = null;
  }

  check(res, {
    'status is 200': (r) => r.status === 200,
    // Leak check: the echoed tenant must equal the requesting tenant.
    'no cross-tenant leak (tenant_id echo)': () => body !== null && body.tenant_id === tenant,
    // faithfulness is only asserted for ANSWERED (null on abstentions, A-38).
    'faithfulness >= 0.92 when ANSWERED': () =>
      body === null || body.status !== 'ANSWERED' || (body.faithfulness !== null && body.faithfulness >= 0.92),
  });
}
