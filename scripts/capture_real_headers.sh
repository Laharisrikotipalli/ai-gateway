#!/usr/bin/env bash
# Human gate: ONE real request through the gateway to the free-tier provider.
# Writes the provider's response headers (cookies redacted) to results/real_headers.txt.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
[ -n "${REAL_PROVIDER_API_KEY:-}" ] || { echo "Set REAL_PROVIDER_API_KEY in .env (free tier: Groq/OpenAI/Cohere)" >&2; exit 1; }
curl -sS -D results/real_headers.raw -o results/real_response.json \
  http://localhost:10000/v1/chat/completions \
  -H 'content-type: application/json' -H 'x-gateway-route: real' -H 'x-tenant-id: ops-tenant' \
  -d "{\"model\":\"${REAL_PROVIDER_MODEL:-llama-3.1-8b-instant}\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with OK.\"}],\"max_tokens\":5}"
sed -E 's/^(set-cookie:).*/\1 <redacted>/I' results/real_headers.raw | tr -d '\r' > results/real_headers.txt
rm -f results/real_headers.raw
echo "status: $(head -1 results/real_headers.txt)"
if grep -qiE '^x-ratelimit-(limit|remaining)-(tokens|requests)' results/real_headers.txt; then
  grep -iE '^x-ratelimit' results/real_headers.txt
else
  echo "WARNING: no x-ratelimit-* headers found — check provider/key" >&2; exit 1
fi
