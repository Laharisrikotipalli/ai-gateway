# Multi-Provider AI Gateway — Envoy, Token Quotas, Local Fallback

One OpenAI-compatible endpoint (`POST :10000/v1/chat/completions`) in front of two hosted
providers (mocked for cost safety) and a local Ollama backstop. The gateway identifies tenants,
enforces **per-tenant token quotas**, injects provider credentials at the edge, and fails over
**A → B → local** on 429, 5xx or a stall before the first token. A harness runs a
**request-count control arm** against the **token-quota treatment arm** under the same load
and fault timeline, and writes every number this README claims to `results/`.

## Quick start

```bash
make up            # builds + starts 8 services, fails if any is unhealthy after 300 s
make smoke         # live check of every core requirement      -> results/smoke.log
make real-headers  # human gate: 1 real free-tier request       -> results/real_headers.txt
make bench         # 2 configs x 3 runs x 10-min fault schedule -> results/gateway.csv (+ extras)
make test          # unit + contract tests, no Docker needed
```

Requirements: Docker with Compose v2, ~4 CPU / 8 GB RAM (Ollama), Python 3.10+ on the host for
the report and smoke scripts. `make up` creates `.env` from `.env.example`. Put your free-tier key
only in `.env`, which is git-ignored. Grafana: http://localhost:3000 · Prometheus: http://localhost:9090.

## Architecture

```mermaid
graph TD
  K6["k6 load_test.js<br/>heavy / normal / bursty tenants<br/>+ fault controller"] -->|"POST /v1/chat/completions<br/>X-Tenant-Id"| RL
  subgraph Envoy["Envoy :10000 (envoy/envoy_*.yaml)"]
    RL["local_ratelimit 50 req/min/tenant<br/>(control arm only)"] --> LUA["Lua token meter<br/>reserve est. tokens / settle usage"]
    LUA --> R["router: retry on 5xx, 429, idle-before-first-byte<br/>previous_priorities"]
    R --> POOL["aggregate cluster llm_pool"]
  end
  LUA <-->|"/v1/check · /v1/record"| Q["token ledger (quota)<br/>hourly quotas 200k/50k/50k"]
  POOL -->|"P0 + Bearer key A"| A["mock provider A"]
  POOL -->|"P1 + Bearer key B"| B["mock provider B<br/>RPM-limited free tier"]
  POOL -->|"P2, circuit breaker = bounded queue"| O["Ollama qwen2.5:0.5b"]
  K6 -.->|"/admin/fault schedule"| A
  P["Prometheus"] -->|"/stats/prometheus"| Envoy
  P -->|/metrics| Q
  P -->|/metrics| A
  P -->|/metrics| B
  G["Grafana"] --> P
  REP["generate_report.py"] -->|PromQL| P
  REP --> CSV["results/gateway.csv"]
```

**The hop that carries the lesson is Lua → ledger.** Before a request is routed, the Lua filter
estimates its cost (body bytes / 4 + `max_tokens`) and asks the ledger to *reserve* those tokens.
After the response, it reads the real `usage` object from the tail of the body (non-stream JSON or
the final SSE chunk), streaming chunks through untouched, and settles the reservation. A request
counter cannot see that one call costs 50 tokens and the next 50,000. The reservation is what keeps
concurrent in-flight requests from overrunning the quota. Fallback happens below this hop, so a
retried request is metered once, against the backend that actually served it.

## Design decisions

| Decision | Why | Evidence |
|---|---|---|
| Data plane is **Envoy v1.31.2**, configured with the primitives Envoy AI Gateway generates. These are an aggregate priority pool, retry with `previous_priorities`, per-backend key injection, and token-cost metering. | Envoy AI Gateway's token-cost global rate limit needs Envoy Gateway's rate-limit service (Redis), which is not available in a self-contained Compose stack. Lua plus a ledger gives the same semantics with no hidden dependency. The same design expressed as `AIGatewayRoute`/`BackendTrafficPolicy` CRDs is in `aigw/aigw_reference.yaml` for the kind/`aigw run` path. **It is not benchmarked; validate it against your pinned aigw version.** | `envoy/`, `aigw/aigw_reference.yaml` |
| Ledger fails **closed** (503) if unreachable | An unmetered request is an uncontrolled cost | `envoy/lua/token_meter.lua` |
| Reserve-then-settle instead of count-after | Counting only after responses lets every in-flight request overshoot | `tests/test_quota_ledger.py::test_reservations_bound_inflight_overrun` |
| Outlier ejection on A/B (5 consecutive 5xx) | During an outage, skip the dead primary instead of paying a retry on every request. 429s don't eject: throttling is transient. | `runs.csv`, `phases.csv` |
| Ollama circuit breaker: 4 in flight, 8 pending, then 503 | A bounded queue. The backstop sheds load rather than letting TTFT grow without limit. | `runs.csv: local_*` |
| Mock B has a 40 req/min limit | A free-tier secondary throttles too, which is what pushes overflow onto the local model | `docker-compose.yml` |
| Stall mode in the mock = bill prompt, never send headers | Retry is only possible before the first byte. This is the case that creates duplicate spend. | `tests/test_mock_provider.py` |

## Requirement map (implementation → verification artifact)

| ID | Implementation | Verify with |
|---|---|---|
| `docker-compose-setup` | `docker-compose.yml` (envoy, mock-provider-a/b, ollama, quota, prometheus, grafana, k6 — all with healthchecks), `make up` | `scripts/wait_healthy.sh` output; `tests/test_contracts.py::test_compose_services_and_healthchecks` |
| `env-secrets-management` | `.env.example`, `.gitignore`, `envoy/render-and-run.sh` renders `${KEY}` placeholders at start; upstream `header_mutation` per cluster; CI scan | `make scan`, `.github/workflows/ci.yml`, `results/smoke.log` (mock rejects calls without the key; gateway call succeeds) |
| `mock-provider-apis` | `src/mock_provider/app.py` — OpenAI schema, `usage`, `/admin/fault` normal/throttle(429+Retry-After)/outage(503)/stall | `tests/test_mock_provider.py`, `results/smoke.log` |
| `local-ollama-backstop` | `ollama` service, `ollama/entrypoint.sh` pre-pulls the model and aliases it as `gateway-chat` | `results/smoke.log` (direct `/v1/chat/completions`) |
| `envoy-routing-setup` | `envoy/envoy_token_quotas.yaml` listener :10000, route `/v1/chat/completions` → `llm_pool` | `tests/test_contracts.py`, `results/smoke.log` |
| `tenant-token-quotas` | Lua meter + `src/quota_service/app.py`, quotas in `inputs/tenants.json` (200k/50k/50k per hour) | `results/smoke.log` (normal tenant 429 below 50,000 metered tokens), `results/gateway.csv` token rows |
| `request-count-limits-config` | `envoy/envoy_request_limits.yaml` — `local_ratelimit`, 50 req/min per tenant, otherwise identical | `tests/test_contracts.py::test_arms_differ_only_in_admission_control` |
| `provider-fallback-logic` | aggregate cluster P0/P1/P2, `retry_on: 5xx,…,retriable-status-codes [429]`, `per_try_idle_timeout` | `results/smoke.log` (served by provider-b, then by local-ollama), `tests/integration/` |
| `metrics-prometheus` | `prometheus/prometheus.yml` scrapes Envoy `/stats/prometheus`, ledger, mocks; Grafana dashboard | `results/smoke.log` (PromQL checks), Grafana "AI Gateway" |
| `k6-load-test-script` | `load_test.js` — 3 tenant scenarios + fault controller; schedule in `inputs/fault_schedules.json` | `results/raw/k6_*.json` |
| `results-csv-output` | `scripts/generate_report.py` (`generate_report.sh` wrapper) | `results/gateway.csv`, `tests/test_secrets_and_report.py` |
| `real-headers-output` | route `x-gateway-route: real` → TLS cluster `real_provider` with injected key; `scripts/capture_real_headers.sh` | `results/real_headers.txt` |

## Experiment design

Written down before the code, as the brief asks:

1. **Quantity measured.** Tokens consumed per tenant versus the intended hourly budget
   (`quota_overrun_pct`). Also failover TTFT (`ttft_p95_ms`, `phases.csv`), the share served
   locally plus queue depth (`served_by_local_pct`, `runs.csv`), and duplicate spend (`runs.csv`).
2. **Baseline.** The request-count arm, 50 req/min per tenant. It is the only variable changed:
   `tests/test_contracts.py::test_arms_differ_only_in_admission_control` asserts that both Envoy
   configs are otherwise identical. Workload and seeds are the same across arms, and the inputs
   are hashed in `inputs/SHA256SUMS`.
3. **Induced mistake.** Judging cost control by request compliance. `gateway_extra.csv` keeps the
   naive metric (`naive_request_budget_used_pct`, `naive_within_request_limit`) next to the token
   columns. The heavy tenant stays within its request limit while its token spend overruns the
   budget by a large multiple.
4. **Checkable artifacts.** These are `results/gateway.csv` (exact 11-column contract),
   `gateway_extra.csv`, `runs.csv`, `phases.csv`, `smoke.log`, `real_headers.txt`, and
   `environment.txt` (hardware, versions, hashes). Raw k6, ledger, mock, and access-log
   snapshots go in `results/raw/`.

**Workload** (`inputs/tenants.json`). The heavy tenant sends 120 req/min of ~2,000-token prompts
with `max_tokens` 256. The normal tenant sends 6 req/min of ~300-token prompts with
`max_tokens` 150. The bursty tenant sends 2 req/min, with three 30-second bursts at 60 req/min,
using ~600-token prompts and `max_tokens` 200.

**Fault timeline** (on provider A). The compressed 10-minute run is 0–2 min normal, 2–5 throttle,
5–8 outage, 8–10 normal. The 1-hour run (`make bench-full`) is 15 min normal, 10 min throttle,
5 min outage, 2 min stall, then normal.

**Metric definitions.**
- `input_tokens` and `output_tokens` are tokens served to the tenant (gateway-metered, any backend).
- `quota_overrun_pct` = max(0, (in + out − budget) / budget × 100), where budget is the hourly
  quota for runs up to one hour (formula from the brief's FAQ).
- `fallbacks` = successful requests not served by provider A, whether reached by retry or because
  A was ejected.
- `ttft_p95_ms` is the k6 time-to-first-byte on `stream=true`. Mocks and Ollama send headers with
  the first token, so this is client-observed TTFT including retries.
- `served_by_local_pct` = local-served requests / successful requests.
- Duplicate spend = provider-billed tokens (mock ledgers) − gateway-metered tokens served by A/B.

## Practitioner anchors

- **Metering dimension (Jimmy Song).** Traditional gateways limit by request count, but LLM cost
  scales with tokens, so tokens are what must be measured and controlled. *Where it shows:* the
  heavy tenant's `quota_overrun_pct` under `config=request` versus `config=token`, next to the
  naive request-compliance column in `gateway_extra.csv`.
- **Fallback is a retry.** Each retry spends more backend time to raise the chance of success.
  *Where it shows:* `runs.csv` duplicate spend. 429s and 503s are never billed, so only stalls
  (1-hour profile) produce it. The table also shows `local_active_max` / `local_overflow_total`,
  which is where the backstop pays for the outage.

## Results

<!-- RESULTS:START -->
### Results (auto-generated by `scripts/generate_report.py` — do not edit by hand)

Runs: 6 · source: `results/gateway.csv`, `results/gateway_extra.csv`, `results/runs.csv`, `results/phases.csv` · hardware: `results/environment.txt`

**Per tenant (mean ± sd across runs)**

| config | tenant | requests | input_tokens | output_tokens | rejected_429 | quota_overrun_pct | naive request-budget used % | fallbacks | ttft_p95_ms | served_by_local_pct |
|---|---|---|---|---|---|---|---|---|---|---|
| request | bursty-tenant | 98.3 ± 9.8 | 41,789.7 ± 1,312.3 | 13,266.7 ± 416.3 | 25.0 ± 7.2 | 10.1 ± 3.5 | 12.5 ± 2.1 | 30.3 ± 2.9 | 3,853.2 ± 3,145.6 | 0.0 ± 0.0 |
| request | heavy-tenant | 1,183.7 ± 17.0 | 876,937.7 ± 7,705.4 | 110,506.7 ± 969.2 | 704.3 ± 19.9 | 393.7 ± 4.3 | 82.2 ± 17.3 | 194.3 ± 10.1 | 2,811.4 ± 2,068.0 | 0.0 ± 0.0 |
| request | normal-tenant | 61.0 ± 0.0 | 14,930.3 ± 805.5 | 7,000.0 ± 377.5 | 9.0 ± 2.6 | 0.0 ± 0.0 | 9.0 ± 2.2 | 23.0 ± 1.0 | 3,530.9 ± 2,902.8 | 0.0 ± 0.0 |
| token | bursty-tenant | 104.0 ± 0.0 | 37,803.0 ± 0.0 | 12,000.0 ± 0.0 | 44.0 ± 0.0 | 0.0 ± 0.0 | 11.8 ± 0.1 | 28.0 ± 0.0 | 346.5 ± 50.2 | 0.0 ± 0.0 |
| token | heavy-tenant | 1,201.0 ± 0.0 | 164,550.7 ± 21,111.7 | 20,736.0 ± 2,660.4 | 1,111.3 ± 3.8 | 0.0 ± 0.0 | 17.6 ± 0.8 | 0.0 ± 0.0 | 1,971.4 ± 1,893.0 | 0.0 ± 0.0 |
| token | normal-tenant | 60.3 ± 0.6 | 19,300.7 ± 184.8 | 9,050.0 ± 86.6 | 0.0 ± 0.0 | 0.0 ± 0.0 | 11.8 ± 0.2 | 36.0 ± 1.0 | 783.7 ± 271.5 | 0.0 ± 0.0 |

**Per run: duplicate spend and local backstop saturation**

| config | run | provider-billed tokens | gateway-metered provider tokens | duplicate spend (tokens) | duplicate % | local in-flight max | local pending max | local overflow (503) | local requests |
|---|---|---|---|---|---|---|---|---|---|
| request | 1 | 1076839 | 1076839 | 0 | 0.00 | 4 | 8 | 25 | 65 |
| request | 2 | 1059919 | 1059919 | 0 | 0.00 | 4 | 8 | 21 | 62 |
| request | 3 | 1058823 | 1056535 | 2288 | 0.22 | 4 | 8 | 24 | 69 |
| token | 1 | 277008 | 277008 | 0 | 0.00 | 0 | 0 | 0 | 0 |
| token | 2 | 236304 | 236304 | 0 | 0.00 | 0 | 0 | 0 | 0 |
| token | 3 | 277009 | 277009 | 0 | 0.00 | 0 | 0 | 0 | 0 |

**TTFT by fault phase (ms, all tenants)**

| config | run | phase | requests | ok | p50 | p95 |
|---|---|---|---|---|---|---|
| request | 1 | baseline | 284 | 192 | 166.7 | 349.4 |
| request | 1 | outage | 412 | 123 | 171.4 | 30248.2 |
| request | 1 | recovery | 257 | 118 | 153.7 | 437.2 |
| request | 1 | throttle | 412 | 120 | 175.5 | 434.1 |
| request | 2 | baseline | 286 | 194 | 147.3 | 394.1 |
| request | 2 | outage | 92 | 35 | 202.0 | 228133.5 |
| request | 2 | recovery | 561 | 193 | 195.6 | 30003.1 |
| request | 2 | throttle | 411 | 119 | 203.2 | 1070.8 |
| request | 3 | baseline | 286 | 194 | 159.6 | 502.8 |
| request | 3 | outage | 360 | 125 | 200.7 | 30321.9 |
| request | 3 | recovery | 255 | 102 | 182.0 | 451.7 |
| request | 3 | throttle | 413 | 120 | 177.4 | 338.3 |
| token | 1 | baseline | 286 | 132 | 156.3 | 3532.6 |
| token | 1 | outage | 413 | 18 | 206.9 | 444.4 |
| token | 1 | recovery | 253 | 11 | 233.6 | 1383.9 |
| token | 1 | throttle | 413 | 46 | 220.6 | 422.6 |
| token | 2 | baseline | 279 | 112 | 164.4 | 1309.9 |
| token | 2 | outage | 413 | 18 | 160.0 | 227.0 |
| token | 2 | recovery | 259 | 13 | 150.6 | 252.5 |
| token | 2 | throttle | 415 | 47 | 186.5 | 317.7 |
| token | 3 | baseline | 287 | 132 | 164.5 | 440.1 |
| token | 3 | outage | 412 | 18 | 180.4 | 280.9 |
| token | 3 | recovery | 253 | 11 | 177.4 | 356.9 |
| token | 3 | throttle | 413 | 46 | 185.6 | 433.8 |
<!-- RESULTS:END -->

**Write-up checklist.** After `make bench`, answer each item with a cell from the table above:
(1) heavy-tenant overrun, request arm vs token arm (`gateway.csv:quota_overrun_pct`, token columns);
(2) failover TTFT during the outage (`phases.csv`, phase=outage vs baseline);
(3) local share and queue depth (`served_by_local_pct`, `runs.csv:local_*`);
(4) whether fallback caused duplicate spend (`runs.csv:duplicate_spend_tokens`; run `make bench-full`
for the stall phase). Report the mean ± sd over the three runs, and quote hardware from `environment.txt`.

## Limitations and sensitivity

- Absolute TTFT on the local path depends entirely on CPU. Compare arms on the same machine.
  To scale down, use a smaller model or fewer heavy VUs (`inputs/tenants.json`) and record the change.
- The mock tokenizer is chars/4. The real provider's `usage` will differ, but both arms share the
  same bias.
- If Ollama omits `usage` in a stream, the meter estimates (≈1 token per delta) and counts these
  in `gateway_extra.csv:estimated_usage_responses`.
- The quota window is fixed and resets at run start (`/admin/run`). Production would use a sliding
  window in shared storage (Redis) for multiple gateway replicas.

## Layout

```
envoy/            Envoy Dockerfile, render script, envoy_token_quotas.yaml, envoy_request_limits.yaml, lua/token_meter.lua
aigw/             Envoy AI Gateway CRD expression of the same design (reference)
src/              mock_provider (A/B), quota_service (token ledger)
load_test.js      k6 tenants + fault controller
scripts/          run_bench.sh, smoke.sh, generate_report.py, capture_real_headers.sh, fault_inject.py, scan_secrets.py, gen_inputs.py
inputs/           tenants, fault schedules, fixed prompts + SHA256SUMS
tests/            unit, contract, Lua, report pipeline, live integration
results/          CSVs, smoke.log, real_headers.txt, environment.txt, raw/
```

## Findings (from results/*.csv; 3 runs per arm, 10-minute compressed fault schedule)

Hardware and versions: `results/environment.txt`. Real provider headers: `results/real_headers.txt`.

**1. Cost containment: token quotas cap the heavy tenant, request-count limits do not.**
Under the request-count arm (50 req/min) the heavy tenant consumed 997,372 / 983,634 / 981,327 tokens against a 200,000-token budget, an overrun of 398.7% / 391.8% / 390.7% (`gateway.csv: quota_overrun_pct`). Under token quotas it consumed 199,011 / 157,837 / 199,012 tokens, an overrun of 0% in every run. The naive metric hides the problem: in the request arm `naive_within_request_limit` is `true` for every tenant (`gateway_extra.csv`), so the heavy tenant looked compliant while spending about 4x its budget. The bursty tenant also overran its 50,000-token budget in the request arm (12.9% / 11.2% / 6.2%) and not at all under token quotas.

**2. Failover latency during the outage.**
In the request arm, p95 TTFT during the outage phase was 30,248 / 228,133 / 30,322 ms against 349-503 ms at baseline (`phases.csv`). The 30 s values equal the 30 s per-try idle timeout: requests that fell through to the local model waited for the timeout. In the token arm the outage p95 was 444 / 227 / 281 ms, but only 18 requests succeeded per run, because the heavy tenant was already over quota, so this is not a like-for-like comparison. The normal tenant's p95 TTFT over a whole run was 3,531 +/- 2,903 ms (request arm) versus 784 +/- 272 ms (token arm): the heavy tenant degraded its neighbour when it was not capped.

**3. Local backstop.**
`served_by_local_pct` is 0 in every row. In the request arm 62-69 requests reached the local shim per run, 21-25 were turned away by the circuit breaker (max 4 in flight, 8 pending; `runs.csv`), and none completed within the 30 s idle timeout. On this CPU-only machine the 0.5B model cannot absorb heavy prompts; the bounded queue shed load instead of letting latency grow without limit. In the token arm no request reached the local model. Fallback to provider B worked: the normal tenant was served by B for 36 / 35 / 37 of its 60 requests, matching the 6 of 10 minutes in which provider A was throttled or down.

**4. Duplicate spend.**
Provider-billed minus gateway-metered tokens was 0 in five of six runs and 2,288 tokens (0.22%) in request run 3 (`runs.csv`). Throttle (429) and outage (503) responses are never billed, so the compressed schedule produces almost no duplicate spend. The stall-before-first-token case that would is only in the 60-minute profile (`make bench-full`), which I did not run.

**Caveats.**
- `rejected_429` counts both the gateway's own refusals and 429s returned by providers after fallback ran out (the normal tenant shows 7-12 in the request arm despite sending 6 req/min).
- Request run 2 lasted 913 s instead of about 610 s because load-generator workers were blocked on the saturated local model; treat it as an outlier.
- Token run 2: the heavy tenant used only 157,837 of 200,000 tokens. The gateway fails closed: 25 requests got `503 ledger-unavailable` (`results/raw/envoy_access_token_run2.jsonl`) when the ledger did not answer within 2 s. A check that times out after the ledger reserved tokens would hold that reservation for up to 10 minutes, which is the likely cause; I did not confirm it.
- Absolute latencies depend on this machine; compare the arms with each other.
