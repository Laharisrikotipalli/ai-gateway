#!/usr/bin/env bash
# Functional verification of every core requirement against the live stack.
# Writes results/smoke.log; exits non-zero on the first failed check.
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; [ -f .env ] && . ./.env; set +a
LOG=results/smoke.log; : > "$LOG"
G=http://localhost:10000/v1/chat/completions
pass=0; fail=0
say() { echo "$*" | tee -a "$LOG"; }
ok() { say "PASS  $1"; pass=$((pass+1)); }
bad() { say "FAIL  $1"; fail=$((fail+1)); }
post() { curl -sS -X POST -H 'content-type: application/json' "$1" -d "$2" >/dev/null; }
body() { printf '{"model":"gateway-chat","messages":[{"role":"user","content":"%s"}],"max_tokens":%s}' "$1" "${2:-16}"; }
fault() { post "http://localhost:$1/admin/fault" "{\"mode\":\"$2\"}"; }
gw() { # tenant body -> prints "status served_by attempts"
  curl -sS -o /tmp/smoke_body.json -D /tmp/smoke_hdr.txt -w '%{http_code}' "$G" \
    -H 'content-type: application/json' -H "x-tenant-id: $1" -d "$2" > /tmp/smoke_code.txt
  local sb at; sb=$(grep -i '^x-served-by:' /tmp/smoke_hdr.txt | tr -d '\r' | awk '{print $2}')
  at=$(grep -i '^x-envoy-attempt-count:' /tmp/smoke_hdr.txt | tr -d '\r' | awk '{print $2}')
  echo "$(cat /tmp/smoke_code.txt) ${sb:-none} ${at:-1}"
}
say "# smoke $(date -u +%FT%TZ)"
post http://localhost:8000/admin/run '{"config":"smoke","run":"0","mode":"token"}'
fault 8081 normal; fault 8082 normal

# mock-provider-apis
c=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8081/v1/chat/completions -H 'content-type: application/json' -d "$(body hi)")
[ "$c" = 401 ] && ok "mock-provider-apis: direct call without key rejected (401)" || bad "mock without key -> $c"
r=$(curl -s http://localhost:8081/v1/chat/completions -H 'content-type: application/json' -H "authorization: Bearer ${PROVIDER_A_API_KEY}" -d "$(body hi 12)")
echo "$r" | python3 -c 'import json,sys;u=json.load(sys.stdin)["usage"];assert u["completion_tokens"]==12 and u["total_tokens"]==u["prompt_tokens"]+12' \
  && ok "mock-provider-apis: OpenAI schema + usage object" || bad "mock schema: $r"
fault 8081 throttle
c=$(curl -s -D - -o /dev/null http://localhost:8081/v1/chat/completions -H 'content-type: application/json' -H "authorization: Bearer ${PROVIDER_A_API_KEY}" -d "$(body hi)")
echo "$c" | grep -q '^HTTP/1.1 429' && echo "$c" | grep -qi '^retry-after:' && ok "mock-provider-apis: throttle -> 429 + Retry-After" || bad "throttle state"
fault 8081 outage
c=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8081/v1/chat/completions -H 'content-type: application/json' -H "authorization: Bearer ${PROVIDER_A_API_KEY}" -d "$(body hi)")
[ "$c" = 503 ] && ok "mock-provider-apis: outage -> 503" || bad "outage -> $c"
fault 8081 normal

# local-ollama-backstop
r=$(curl -s --max-time 120 http://localhost:11434/v1/chat/completions -H 'content-type: application/json' -d "$(body 'Say OK' 8)")
echo "$r" | python3 -c 'import json,sys;d=json.load(sys.stdin);assert d["choices"][0]["message"]["content"]' \
  && ok "local-ollama-backstop: /v1/chat/completions generates text" || bad "ollama: $r"

# envoy-routing-setup + env-secrets-management (edge key injection: mock demands the key, client sends none)
read -r s sb at <<<"$(gw normal-tenant "$(body hello)")"
[ "$s" = 200 ] && [ "$sb" = provider-a ] && ok "envoy-routing-setup: :10000 -> provider-a with edge-injected key (status=$s)" || bad "gateway route: $s $sb"
c=$(curl -s -o /dev/null -w '%{http_code}' "$G" -H 'content-type: application/json' -d "$(body hi)")
[ "$c" = 401 ] && ok "tenant-token-quotas: request without X-Tenant-Id rejected (401)" || bad "no tenant -> $c"

# provider-fallback-logic
fault 8081 throttle
read -r s sb at <<<"$(gw normal-tenant "$(body fallback)")"
[ "$s" = 200 ] && [ "$sb" = provider-b ] && ok "provider-fallback-logic: A=429 -> served by provider-b (attempts=$at)" || bad "throttle fallback: $s $sb $at"
fault 8081 outage
read -r s sb at <<<"$(gw normal-tenant "$(body fallback)")"
[ "$s" = 200 ] && [ "$sb" = provider-b ] && ok "provider-fallback-logic: A=503 -> served by provider-b (attempts=$at)" || bad "outage fallback: $s $sb $at"
fault 8082 outage
read -r s sb at <<<"$(gw normal-tenant "$(body 'Say OK' 8)")"
[ "$s" = 200 ] && [ "$sb" = local-ollama ] && ok "provider-fallback-logic: A,B down -> served by local-ollama (attempts=$at)" || bad "local fallback: $s $sb $at"
fault 8081 normal; fault 8082 normal

# tenant-token-quotas: push normal-tenant past 50,000 tokens
post http://localhost:8000/admin/run '{"config":"smoke","run":"0","mode":"token"}'
BIG=$(python3 -c 'import json;print(json.load(open("inputs/prompts.json"))["heavy"][0].replace(chr(10)," "))')
got429=0; n=0
for i in $(seq 1 40); do
  n=$i; read -r s sb at <<<"$(gw normal-tenant "$(body "$BIG" 2000)")"
  [ "$s" = 429 ] && { got429=1; break; }
done
used=$(curl -s http://localhost:8000/v1/stats | python3 -c 'import json,sys;t=json.load(sys.stdin)["tenants"]["normal-tenant"];print(t["input_tokens"]+t["output_tokens"])')
[ "$got429" = 1 ] && [ "$used" -le 50000 ] && ok "tenant-token-quotas: normal-tenant 429 after ${n} requests, metered=${used} <= 50000" || bad "quota: got429=$got429 used=$used"
grep -qi '^x-gateway-reject: token-quota' /tmp/smoke_hdr.txt && ok "tenant-token-quotas: 429 originated at the gateway (x-gateway-reject: token-quota)" || bad "429 origin"

# metrics-prometheus
sleep 6
for q in envoy_cluster_upstream_rq_total gateway_tokens_total mock_requests_total; do
  n=$(curl -s "http://localhost:9090/api/v1/query?query=${q}" | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["data"]["result"]))')
  [ "${n:-0}" -gt 0 ] && ok "metrics-prometheus: ${q} ingested (${n} series)" || bad "prometheus ${q}"
done
post http://localhost:8000/admin/run '{"config":"token","run":"0","mode":"token"}'
say "# ${pass} passed, ${fail} failed"
[ "$fail" -eq 0 ]
