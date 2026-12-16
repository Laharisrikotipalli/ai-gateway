#!/usr/bin/env bash
# Experiment harness: 2 limit configurations x RUNS runs x the fault schedule.
#   control   = request  (envoy_request_limits.yaml, 50 req/min per tenant)
#   treatment = token    (envoy_token_quotas.yaml, 200k/50k/50k tokens per hour)
# Only the admission-control variable changes between arms; workload (fixed
# prompts, seeds, arrival rates) and fault timeline are identical.
#
# Env: RUNS (3) RUN_MINUTES (10 | 60) CONFIGS ("request token") COOLDOWN_S (20)
set -euo pipefail
cd "$(dirname "$0")/.."
RUNS="${RUNS:-3}"; RUN_MINUTES="${RUN_MINUTES:-10}"; CONFIGS="${CONFIGS:-request token}"; COOLDOWN_S="${COOLDOWN_S:-20}"
mkdir -p results/raw
scripts/record_env.sh > results/environment.txt
echo "run_minutes: ${RUN_MINUTES}" >> results/environment.txt
echo "runs_per_config: ${RUNS}" >> results/environment.txt

post() { local data="${2:-}"; [ -z "$data" ] && data='{}'; curl -fsS -X POST -H 'content-type: application/json' "$1" -d "$data" >/dev/null; }

for cfg in $CONFIGS; do
  case "$cfg" in
    request) file=envoy_request_limits.yaml; mode=request ;;
    token)   file=envoy_token_quotas.yaml;   mode=token ;;
    *) echo "unknown config $cfg" >&2; exit 1 ;;
  esac
  for run in $(seq 1 "$RUNS"); do
    echo "=== config=${cfg} run=${run} (${RUN_MINUTES} min) ==="
    # Fresh Envoy per run: empty rate-limit buckets, no outlier ejections, zeroed stats.
    ENVOY_CONFIG="$file" docker compose up -d --force-recreate --no-deps envoy >/dev/null
    scripts/wait_healthy.sh 120 envoy
    post "http://localhost:8000/admin/run" "{\"config\":\"${cfg}\",\"run\":\"${run}\",\"mode\":\"${mode}\"}"
    post "http://localhost:8081/admin/reset"
    post "http://localhost:8082/admin/reset"
    start=$(date +%s)
    docker compose exec -T \
      -e CONFIG="$cfg" -e RUN="$run" -e RUN_MINUTES="$RUN_MINUTES" -e SEED="$((1000 + run))" \
      k6 k6 run --quiet load_test.js || echo "k6 exited non-zero (thresholds are informational)"
    end=$(date +%s)
    sleep 8   # let async usage records + one Prometheus scrape land
    curl -fsS http://localhost:8000/v1/stats   > "results/raw/ledger_${cfg}_run${run}.json"
    curl -fsS http://localhost:8081/admin/stats > "results/raw/mock_provider-a_${cfg}_run${run}.json"
    curl -fsS http://localhost:8082/admin/stats > "results/raw/mock_provider-b_${cfg}_run${run}.json"
    docker compose logs --no-log-prefix --since "${start}" envoy 2>/dev/null | grep '^{' > "results/raw/envoy_access_${cfg}_run${run}.jsonl" || true
    printf '{"config":"%s","run":"%s","envoy_config":"%s","start":%s,"end":%s,"run_minutes":%s,"seed":%s}\n' \
      "$cfg" "$run" "$file" "$start" "$end" "$RUN_MINUTES" "$((1000 + run))" > "results/raw/meta_${cfg}_run${run}.json"
    sleep "$COOLDOWN_S"
  done
done
# Leave the stack on the treatment arm.
ENVOY_CONFIG=envoy_token_quotas.yaml docker compose up -d --force-recreate --no-deps envoy >/dev/null
python3 scripts/generate_report.py
