// load_test.js — multi-tenant load + fault schedule for the AI gateway.
//
//   docker compose exec k6 k6 run load_test.js            (inside the stack)
//   k6 run load_test.js                                   (from the host; gateway on localhost:10000)
//
// Env: CONFIG (token|request), RUN, RUN_MINUTES (10 compressed | 60 full), FAULTS (1|0),
//      STREAM (1|0), SEED, GATEWAY_URL, MOCK_A_ADMIN, RESULTS_DIR.
//
// TTFT: requests use stream=true; the mocks and Ollama emit response headers only
// with the first token, so k6's timings.waiting (time to first byte) is TTFT as the
// client sees it — including any gateway retries/fallback.
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';
import exec from 'k6/execution';

const TENANT_FILE = JSON.parse(open('./inputs/tenants.json'));
const TENANTS = TENANT_FILE.tenants;
const PROMPTS = JSON.parse(open('./inputs/prompts.json'));
const SCHEDULES = JSON.parse(open('./inputs/fault_schedules.json'));

const GATEWAY = __ENV.GATEWAY_URL || 'http://localhost:10000';
const MOCK_A_ADMIN = __ENV.MOCK_A_ADMIN || 'http://localhost:8081';
const RUN_MINUTES = Number(__ENV.RUN_MINUTES || 10);
const CONFIG = __ENV.CONFIG || 'token';
const RUN = __ENV.RUN || '1';
const SEED = Number(__ENV.SEED || 1000);
const FAULTS = (__ENV.FAULTS || '1') !== '0';
const STREAM = (__ENV.STREAM || '1') !== '0';
const RESULTS_DIR = __ENV.RESULTS_DIR || 'results/raw';
const TOTAL_S = Math.round(RUN_MINUTES * 60);

function faultSchedule() {
  const key = String(RUN_MINUTES);
  if (SCHEDULES[key]) return SCHEDULES[key];
  const f = TOTAL_S / 600;
  return SCHEDULES['10'].map((p) => ({ start_s: Math.round(p.start_s * f), end_s: Math.round(p.end_s * f), mode: p.mode, phase: p.phase }));
}
const PHASES = faultSchedule();
const PHASE_NAMES = [...new Set(PHASES.map((p) => p.phase))];
const LOAD_TENANTS = Object.keys(TENANTS).filter((t) => TENANTS[t].load_profile);

function phaseAt(elapsedS) {
  for (const p of PHASES) if (elapsedS >= p.start_s && elapsedS < p.end_s) return p.phase;
  return PHASES[PHASES.length - 1].phase;
}

function scenarioFor(tenant) {
  const lp = TENANTS[tenant].load_profile;
  const common = { exec: 'tenantTraffic', env: { TENANT: tenant }, preAllocatedVUs: lp.pre_vus, maxVUs: lp.max_vus, gracefulStop: '60s', tags: { tenant } };
  if (lp.executor === 'constant') {
    return { executor: 'constant-arrival-rate', rate: lp.rate_per_min, timeUnit: '1m', duration: `${TOTAL_S}s`, ...common };
  }
  // Bursty: a low baseline with short bursts at fixed fractions of the run.
  const stages = [];
  let t = 0;
  for (const frac of lp.burst_at_fraction) {
    const b = Math.round(frac * TOTAL_S);
    if (b > t) stages.push({ target: lp.base_per_min, duration: `${b - t}s` });
    stages.push({ target: lp.burst_per_min, duration: '1s' });
    stages.push({ target: lp.burst_per_min, duration: `${lp.burst_seconds - 2}s` });
    stages.push({ target: lp.base_per_min, duration: '1s' });
    t = b + lp.burst_seconds;
  }
  if (TOTAL_S > t) stages.push({ target: lp.base_per_min, duration: `${TOTAL_S - t}s` });
  return { executor: 'ramping-arrival-rate', startRate: lp.base_per_min, timeUnit: '1m', stages, ...common };
}

const scenarios = {};
for (const t of LOAD_TENANTS) scenarios[t.replace('-tenant', '_tenant')] = scenarioFor(t);
if (FAULTS) {
  scenarios.fault_schedule = { executor: 'per-vu-iterations', vus: 1, iterations: 1, maxDuration: `${TOTAL_S + 90}s`, exec: 'faultController', tags: { role: 'control' } };
}

// Submetric thresholds make per-tenant / per-phase values appear in the summary JSON.
const thresholds = { checks: ['rate>0.5'] };
for (const t of LOAD_TENANTS) {
  for (const m of ['tenant_requests', 'tenant_ok', 'tenant_429', 'tenant_errors']) thresholds[`${m}{tenant:${t}}`] = ['count>=0'];
  thresholds[`ttft_ms{tenant:${t}}`] = ['p(95)>=0'];
}
for (const p of PHASE_NAMES) {
  thresholds[`ttft_ms{phase:${p}}`] = ['p(95)>=0'];
  thresholds[`tenant_ok{phase:${p}}`] = ['count>=0'];
  thresholds[`tenant_requests{phase:${p}}`] = ['count>=0'];
}
for (const b of ['provider-a', 'provider-b', 'local-ollama', 'none']) thresholds[`served_by{backend:${b}}`] = ['count>=0'];

export const options = {
  scenarios,
  thresholds,
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)', 'count'],
  discardResponseBodies: true,
  tags: { config: CONFIG, run: String(RUN) },
};

const reqs = new Counter('tenant_requests');
const ok = new Counter('tenant_ok');
const rejected = new Counter('tenant_429');
const errors = new Counter('tenant_errors');
const servedBy = new Counter('served_by');
const ttft = new Trend('ttft_ms', true);

export function setup() {
  const r = http.get(`${GATEWAY}/v1/models`, { headers: { 'x-tenant-id': 'ops-tenant' } });
  console.log(`config=${CONFIG} run=${RUN} minutes=${RUN_MINUTES} faults=${FAULTS} gateway=${GATEWAY} probe=${r.status}`);
  return { start: Date.now() };
}

export function faultController(data) {
  for (const p of PHASES) {
    const wait = p.start_s - (Date.now() - data.start) / 1000;
    if (wait > 0) sleep(wait);
    const r = http.post(`${MOCK_A_ADMIN}/admin/fault`, JSON.stringify({ mode: p.mode, retry_after: 30 }),
      { headers: { 'content-type': 'application/json' }, tags: { role: 'control' } });
    console.log(`[fault] t=${Math.round((Date.now() - data.start) / 1000)}s provider-a -> ${p.mode} (${r.status})`);
  }
  const rest = TOTAL_S - (Date.now() - data.start) / 1000;
  if (rest > 0) sleep(rest);
  http.post(`${MOCK_A_ADMIN}/admin/fault`, JSON.stringify({ mode: 'normal' }), { headers: { 'content-type': 'application/json' }, tags: { role: 'control' } });
}

export function tenantTraffic(data) {
  const tenant = __ENV.TENANT;
  const lp = TENANTS[tenant].load_profile;
  const pool = PROMPTS[lp.prompt_class];
  const i = (exec.scenario.iterationInTest + SEED) % pool.length;
  const phase = phaseAt((Date.now() - data.start) / 1000);
  const body = {
    model: 'gateway-chat',
    messages: [{ role: 'system', content: 'You are a concise assistant.' }, { role: 'user', content: pool[i] }],
    max_tokens: lp.max_tokens,
    temperature: 0,
    seed: SEED,
    stream: STREAM,
  };
  if (STREAM) body.stream_options = { include_usage: true };
  const tags = { tenant, phase };
  const res = http.post(`${GATEWAY}/v1/chat/completions`, JSON.stringify(body), {
    headers: { 'content-type': 'application/json', 'x-tenant-id': tenant },
    timeout: '180s',
    tags,
    responseCallback: http.expectedStatuses(200, 429),
  });
  reqs.add(1, tags);
  if (res.status === 200) {
    ok.add(1, tags);
    ttft.add(res.timings.waiting, tags);
    servedBy.add(1, { tenant, phase, backend: res.headers['X-Served-By'] || 'none' });
  } else if (res.status === 429) {
    rejected.add(1, { ...tags, reject: res.headers['X-Gateway-Reject'] || 'upstream' });
  } else {
    errors.add(1, { ...tags, status: String(res.status) });
  }
  check(res, { 'status is 200 or an expected 429': (r) => r.status === 200 || r.status === 429 });
}

export function handleSummary(data) {
  const out = {};
  out[`${RESULTS_DIR}/k6_${CONFIG}_run${RUN}.json`] = JSON.stringify({ meta: { config: CONFIG, run: RUN, run_minutes: RUN_MINUTES, seed: SEED, stream: STREAM, phases: PHASES }, ...data }, null, 1);
  const m = data.metrics;
  const line = LOAD_TENANTS.map((t) => {
    const g = (k) => (m[`${k}{tenant:${t}}`] ? m[`${k}{tenant:${t}}`].values.count : 0);
    const p95 = m[`ttft_ms{tenant:${t}}`] ? Math.round(m[`ttft_ms{tenant:${t}}`].values['p(95)'] || 0) : 0;
    return `${t}: sent=${g('tenant_requests')} ok=${g('tenant_ok')} 429=${g('tenant_429')} err=${g('tenant_errors')} ttft_p95=${p95}ms`;
  }).join('\n');
  out.stdout = `\n[${CONFIG} run ${RUN}]\n${line}\n`;
  return out;
}
